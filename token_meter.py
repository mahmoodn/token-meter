#!/usr/bin/env python3
"""Claude Code token meter.

Tails the local Claude Code transcripts (~/.claude/projects/**/*.jsonl), turns the
`usage` block of every API response into per-second / per-minute buckets, and serves
a live dashboard on http://127.0.0.1:8765. Standard library only; costs no tokens.
"""
import argparse
import atexit
import getpass
import json
import math
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

# Series order is shared with the dashboard: thinking, text/tool output, fresh input,
# cache write, cache read.
FIELDS = ("think", "out", "in", "cw", "cr")
# Every bucket / message vector is FIELDS plus one more slot holding the response's list
# price in $ (see list_cost). It rides along so it is spread, split by model/project and
# pruned exactly like the tokens it belongs to; it is never sent as a token series.
COST = len(FIELDS)
VEC_LEN = COST + 1
SEC_KEEP = 2 * 3600          # per-second buckets kept in memory
HISTORY_KEEP = 8 * 86400     # per-minute buckets / message index kept in memory
MAX_SPREAD = 300             # longest window a single response is spread over (s)
ACTIVE_SECONDS = 30          # activity within this many seconds counts as "working"
TOOL_STALE = 3600            # a tool call with no result after this long is ignored
CUM_DAYS = 7                # cumulative totals run from local midnight this many days ago
WEB_SEARCH_COST = 0.01       # $/request ($10 per 1k), billed per call rather than per token
CALIBRATE_MIN_USD = 1.0      # Claude Code must have billed this much on a model before its ratio overrides PRICING
SYNTHETIC_MODEL = "<synthetic>"   # Claude Code's placeholder "model" for messages it wrote itself, not the API

# range key -> (span seconds, bucket seconds)
RANGES = {
    "1m": (60, 1),
    "15m": (900, 5),
    "1h": (3600, 10),
    "5h": (18000, 60),  # matches Claude's 5-hour session rate-limit window (see CLAUDE.md)
    "24h": (86400, 300),
    "7d": (604800, 1800),
}

# $/MTok, per model: base input, output (thinking + text/tool calls both bill at this
# rate) and cache read. Source: platform.claude.com/docs/en/about-claude/pricing
# (checked 2026-12-24). Cache writes aren't listed because they are the same multiple of
# base input on every model (CACHE_WRITE_5M / CACHE_WRITE_1H); cache reads are, because
# they aren't: 0.1x base input on most models, 0.05x on Opus/Sonnet 5.5 and 5.6, 0.025x
# on Fable/Mythos 5.1 and 5.2.
#
# `long` = (prompt tokens, multiplier): a request whose whole prompt (fresh + cache write
# + cache read) is over the threshold pays every rate times the multiplier. Only Haiku 5.5
# has one; every other 1M-window model is flat across the window.
#
# This is a *seed*, not the source of truth, and nobody needs to keep it current.
# Meter._rates() checks it against Claude Code's own accounting, which Claude Code writes
# into every transcript as `type: "cost-state"` entries priced with the rates built into
# its own release — so once a model has real history here, a stale entry (or a missing
# one) is corrected at runtime with no edit, no push and no pull. The table is what you
# see for a model with under $1 of history on this machine, or on a Claude Code too old
# to write cost-state. It's still worth bumping now and then so a fresh install starts
# close, and because the correction is one factor per model: it fixes totals, not a wrong
# ratio between two rates (Sonnet 5.5 sat here with twice its real cache-read price).
#
# Checked 2026-12-24 against every cost-state on this machine: Opus 5.5 and Sonnet 5.5
# reproduce Claude Code's figure to the 4th decimal; Haiku 5.5 lands between its two
# tiers, which is as far as those records can confirm it (they don't split by tier).
#
# Not counted: web search, billed per request ($10/1k) rather than per token. It's in
# the transcript as `usage.server_tool_use.web_search_requests` if it ever matters.
#
# A model that is neither here nor in Claude Code's cost records (or "<synthetic>",
# its placeholder for non-model-generated entries) costs $0 rather than erroring.
# This is an estimate of equivalent pay-as-you-go API cost for comparison, not a real
# bill — Claude Pro/Max/Ultra subscriptions aren't metered per token.
PRICING = {
    "claude-opus-5-6":   {"in": 4.00,  "out": 20.00, "cr": 0.20},
    "claude-opus-5-5":   {"in": 4.00,  "out": 20.00, "cr": 0.20},
    "claude-opus-5":     {"in": 5.00,  "out": 25.00, "cr": 0.50},
    "claude-opus-4-8":   {"in": 5.00,  "out": 25.00, "cr": 0.50},
    "claude-opus-4-7":   {"in": 5.00,  "out": 25.00, "cr": 0.50},
    "claude-opus-4-6":   {"in": 5.00,  "out": 25.00, "cr": 0.50},
    "claude-opus-4-5":   {"in": 5.00,  "out": 25.00, "cr": 0.50},
    "claude-sonnet-5-6": {"in": 2.00,  "out": 10.00, "cr": 0.10},
    "claude-sonnet-5-5": {"in": 2.00,  "out": 10.00, "cr": 0.10},
    "claude-sonnet-5":   {"in": 2.00,  "out": 10.00, "cr": 0.20},
    "claude-sonnet-4-6": {"in": 3.00,  "out": 15.00, "cr": 0.30},
    "claude-fable-5-2":  {"in": 8.00,  "out": 40.00, "cr": 0.20},
    "claude-fable-5-1":  {"in": 10.00, "out": 50.00, "cr": 0.25},
    "claude-fable-5":    {"in": 10.00, "out": 50.00, "cr": 1.00},
    "claude-mythos-5-2": {"in": 8.00,  "out": 40.00, "cr": 0.20},
    "claude-mythos-5-1": {"in": 10.00, "out": 50.00, "cr": 0.25},
    "claude-mythos-5":   {"in": 10.00, "out": 50.00, "cr": 1.00},
    "claude-haiku-5-5":  {"in": 0.10,  "out": 0.50,  "cr": 0.01, "long": (100_000, 5.0)},
    "claude-haiku-4-5":  {"in": 1.00,  "out": 5.00,  "cr": 0.10},
}
# Cache-write price as a multiple of base input, by cache lifetime. Which one applies is
# per response, in `usage.cache_creation`: on a subscription Claude Code caches the main
# conversation for 1 hour and nearly everything else (subagents, compaction, titles) for
# 5 minutes, and drops the main conversation to 5 minutes on usage credits or an API key
# (code.claude.com/docs/en/prompt-caching). Pricing every write at 1h, as this did when
# only main-thread writes had been seen, overcharges subagent writes by 60%.
CACHE_WRITE_5M = 1.25
CACHE_WRITE_1H = 2.0
# Multipliers on every rate of a response, reported in its own `usage`: fast mode
# (`speed: "fast"`) and US-only inference (`inference_geo: "us"`).
FAST_MULT = 2.0
US_GEO_MULT = 1.1
# Assumed rates for a model the table has never heard of, in units of its base input
# price. Meter._rates derives that base price from Claude Code's cost records; this only
# decides how the total is distributed over token types. Output at 5x holds for every
# model on the pricing page; cache read doesn't (see PRICING) and 0.05x is what the
# latest Opus and Sonnet use.
PRICE_SHAPE = {"in": 1.0, "out": 5.0, "cr": 0.05}

# Context window size (tokens), per model. Every current model runs with its 1M window
# by default in Claude Code; Opus/Sonnet 4.6 reach it only through their `[1m]` variant.
# Nothing in the transcript states the active window, so this errs large deliberately. A
# model with no entry here just doesn't get the "context filling up" hint. See also the
# >100% backstop in renderHints().
CONTEXT_LIMITS = {
    "claude-opus-5-6":   1_000_000,
    "claude-opus-5-5":   1_000_000,
    "claude-opus-5":     1_000_000,
    "claude-opus-4-8":   1_000_000,
    "claude-opus-4-7":   1_000_000,
    "claude-opus-4-6":   1_000_000,
    "claude-opus-4-5":     200_000,
    "claude-sonnet-5-6": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-sonnet-5":   1_000_000,
    "claude-sonnet-4-6": 1_000_000,
    "claude-fable-5-2":  1_000_000,
    "claude-fable-5-1":  1_000_000,
    "claude-fable-5":    1_000_000,
    "claude-mythos-5-2": 1_000_000,
    "claude-mythos-5-1": 1_000_000,
    "claude-mythos-5":   1_000_000,
    "claude-haiku-5-5":  1_000_000,
    "claude-haiku-4-5":    200_000,
}
# Where Claude Code compacts by default, which since v2.1.334 is well short of the window:
# `auto` is 400k on models with a native 1M window (code.claude.com/docs/en/model-config).
# That is the limit a conversation actually runs into, so the hint measures against it —
# 70% of 1M is never reached by a session that compacts at 400k. The setting itself isn't
# in the transcript, so a model seen past this size on the main thread is taken to be
# running with a larger window and falls back to CONTEXT_LIMITS (Meter.snapshot).
AUTO_COMPACT_WINDOW = 400_000
AUTO_COMPACT_OVERRIDES = {"claude-opus-4-6": 200_000, "claude-sonnet-4-6": 200_000}

# A model's legend color slot (`--m1`..`--m5` in the dashboard), fixed by model line
# rather than by first-used order: an order-based slot changed color whenever a model
# aged out of the retention window, which read as "Sonnet is sometimes red, sometimes
# green" across relaunches days apart. Opus has two slots, since it's the default model
# and two versions of it are the most likely pair to be in use at once.
#
# Listed newest first within a line, because there are more models than slots: when two
# live models share one, the newer keeps it and the older goes grey (see _color_slots) —
# the same color twice would claim they're the same model. An unlisted model is grey.
MODEL_COLOR_SLOT = {
    "claude-haiku-5-5":  0,
    "claude-haiku-4-5":  0,
    "claude-sonnet-5-6": 1,
    "claude-sonnet-5-5": 1,
    "claude-sonnet-5":   1,
    "claude-sonnet-4-6": 1,
    "claude-opus-5-6":   2,
    "claude-opus-5-5":   3,
    "claude-opus-5":     2,
    "claude-opus-4-8":   3,
    "claude-opus-4-7":   2,
    "claude-opus-4-6":   3,
    "claude-opus-4-5":   2,
    "claude-fable-5-2":  4,
    "claude-fable-5-1":  4,
    "claude-fable-5":    4,
}


def _model_key(model):
    """Table lookup key for a model id. Claude Code reports some models with a release
    date suffix (`claude-haiku-4-5-20251001`) and some without (`claude-sonnet-5`), and
    selects some long-context variants with a `[1m]` one; without stripping them, such an
    id silently misses PRICING and prices as free."""
    return re.sub(r"(-\d{8})?(\[1m\])?$", "", model or "", count=1)


def _color_slots(models):
    """{model id: color slot or None} for the live models, newest claimant of a slot first."""
    live = {_model_key(m) for m in models}
    owner = {}
    for key, slot in MODEL_COLOR_SLOT.items():
        if key in live:
            owner.setdefault(slot, key)
    slots = {key: slot for slot, key in owner.items()}
    return {m: slots.get(_model_key(m)) for m in models}


def _token_cost(price, out, inp, cw5, cw1h, cr):
    """$ for these tokens at a PRICING-shaped entry's base rates, before any multiplier."""
    base = price["in"]
    return (
        out * price["out"] + inp * base
        + cw5 * base * CACHE_WRITE_5M + cw1h * base * CACHE_WRITE_1H + cr * price["cr"]
    ) / 1e6


def list_cost(model, usage, is_sub=False):
    """`(cost, multiplier)` of one response at list price. The multiplier (long prompt,
    fast mode, US inference) is already in the cost; it's returned so Meter._rates knows
    how far above base rates this model's usage can go. An unlisted model is priced at
    PRICE_SHAPE, i.e. relative to a $1/MTok input rate, for _rates to scale."""
    def get(key):
        return _num(usage.get(key))

    cw, split = get("cache_creation_input_tokens"), usage.get("cache_creation") or {}
    if "ephemeral_5m_input_tokens" in split or "ephemeral_1h_input_tokens" in split:
        cw1h = min(_num(split.get("ephemeral_1h_input_tokens")), cw)
    else:
        cw1h = 0 if is_sub else cw   # not reported: Claude Code's subscription defaults
    inp, cr = get("input_tokens"), get("cache_read_input_tokens")
    price = PRICING.get(_model_key(model))
    mult = 1.0
    if price:
        # Not for an unlisted model: its rate is derived from a total that already
        # includes any premium, so applying one here would count it twice.
        threshold, factor = price.get("long", (math.inf, 1.0))
        if inp + cw + cr > threshold:
            mult *= factor
        if usage.get("speed") == "fast":
            mult *= FAST_MULT
        if usage.get("inference_geo") == "us":
            mult *= US_GEO_MULT
    return _token_cost(price or PRICE_SHAPE, get("output_tokens"), inp, cw - cw1h, cw1h, cr) * mult, mult


def _bucket_cost(model_bucket, scales):
    """$ cost of a {model: vector} bucket (as stored per second/minute, optionally per
    project), summed across whichever models are priced. `scales` is Meter._rates()'s
    {model key: factor on the list price in the COST slot}. Unpriced models (unknown ids,
    "<synthetic>") contribute $0 rather than raising."""
    if not model_bucket:
        return 0.0
    return sum(vec[COST] * scales.get(_model_key(model), 0.0) for model, vec in model_bucket.items())


def _num(value):
    """A finite number from a transcript field, else 0 — Claude Code's cost-state is
    read on faith, and one odd value shouldn't take the whole snapshot down."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0
    return value


HERE = Path(__file__).resolve().parent

# Slash-command markers: `<command-name>/model</command-name>` etc; the follow-up
# stdout line for `/model` names the model it switched to, e.g. "Set model to `Sonnet 5`".
CMD_RE = re.compile(r"<command-name>/?([\w-]+)</command-name>")
# Only another meter's dashboard on this machine may read /api/data cross-origin or
# POST here; see Handler._cors_origin.
LOCAL_ORIGIN_RE = re.compile(r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$")
MODEL_STDOUT_RE = re.compile(r"<local-command-stdout>Set model to `([^`]+)`")


def parse_ts(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def usage_vector(usage):
    def get(key):
        return usage.get(key) or 0

    output = get("output_tokens")
    thinking = min((usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0, output)
    return (
        thinking,
        output - thinking,
        get("input_tokens"),
        get("cache_creation_input_tokens"),
        get("cache_read_input_tokens"),
    )


def message_text(msg):
    """Best-effort plain text of a transcript `user` entry (prompt, tool result, or
    local slash-command echo)."""
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return None


def request_kind(msg):
    """Classify a transcript `user` entry: 'request' if Claude Code sends it to the API,
    'interrupt' if the user cancelled, None for local-only entries (slash command output)."""
    if not isinstance(msg, dict):
        return None
    content = msg.get("content")
    if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
        return "request"
    text = (message_text(msg) or "").lstrip()
    if text.startswith("[Request interrupted"):
        return "interrupt"
    if not text or text.startswith(("<command-name>", "<local-command-stdout>", "<local-command-caveat>")):
        return None
    return "request"


def _sum_models(model_bucket):
    """Collapse a {model: vector} bucket (as stored per project) into one vector."""
    out = [0.0] * VEC_LEN
    if not model_bucket:
        return out
    for vec in model_bucket.values():
        for i in range(VEC_LEN):
            out[i] += vec[i]
    return out


class Meter:
    def __init__(self, roots, subscription_price=22.0):
        # One or more `~/.claude/projects`-style roots (e.g. a native one plus a WSL
        # one), so usage from multiple Claude Code install locations on the same
        # machine can be merged into a single dashboard.
        self.roots = [Path(r) for r in roots]
        # Reference line for the estimated-cost chart — your flat subscription price,
        # purely for comparison ("am I getting more than $X of value"), not a budget.
        self.subscription_price = subscription_price
        self.lock = threading.Lock()
        # "vector" below is VEC_LEN floats: tokens in FIELDS order, then list price in $.
        self.sec = {}      # epoch second -> vector
        self.minute = {}   # epoch minute -> vector
        self.sec_model = {}      # epoch second -> {model: vector}
        self.minute_model = {}   # epoch minute -> {model: vector}
        self.sec_pm = {}      # epoch second -> {project: {model: vector}}
        self.minute_pm = {}   # epoch minute -> {project: {model: vector}}
        self.models = []          # model ids, fixed order by first-used timestamp (categorical color slot)
        self.model_first_ts = {}  # model id -> earliest timestamp seen (for ordering self.models)
        self.projects = {}        # project key -> {"label": cwd or dir name, "first_ts": ts}
        self.project_models = {}  # project key -> set of model ids seen in that project
        self.events = []   # [ts, kind, extra, project] for session/model/compact/clear markers
        self.msgs = {}     # message id -> [start, end, vector, model, project, is_subagent]
        # transcript path -> {model: (token cost $, out, in, 5m cache write, 1h cache write,
        # cache write of unreported lifetime, cache read)}, the latest of Claude Code's own
        # per-model accounting for that session (see _rates)
        self.cost_state = {}
        self.premium = {}  # model key -> highest list_cost multiplier seen on a response
        self.files = {}    # path -> [offset, partial line, last timestamp, ...]
        self.last_activity = 0.0
        self._last_discover = 0.0
        self._last_prune = 0.0

    # --- ingestion -------------------------------------------------------------

    def _spread(self, start, end, vec, sign, model=None, project=None):
        """Distribute a response's tokens uniformly over [start, end)."""
        if not any(vec):
            return
        if end - start < 1:
            start = end - 1
        duration = end - start
        cutoff = time.time() - HISTORY_KEEP
        t = int(start)
        while t < end:
            frac = (min(end, t + 1) - max(start, t)) / duration
            t_bucket = t
            t += 1
            if frac <= 0 or t_bucket < cutoff:
                continue
            add = [v * frac * sign for v in vec]
            sb = self.sec.setdefault(t_bucket, [0.0] * VEC_LEN)
            mb = self.minute.setdefault(t_bucket // 60, [0.0] * VEC_LEN)
            for i in range(VEC_LEN):
                sb[i] += add[i]
                mb[i] += add[i]
            if model:
                msb = self.sec_model.setdefault(t_bucket, {}).setdefault(model, [0.0] * VEC_LEN)
                mmb = self.minute_model.setdefault(t_bucket // 60, {}).setdefault(model, [0.0] * VEC_LEN)
                for i in range(VEC_LEN):
                    msb[i] += add[i]
                    mmb[i] += add[i]
            if project and model:
                psb = self.sec_pm.setdefault(t_bucket, {}).setdefault(project, {}).setdefault(model, [0.0] * VEC_LEN)
                pmb = self.minute_pm.setdefault(t_bucket // 60, {}).setdefault(project, {}).setdefault(model, [0.0] * VEC_LEN)
                for i in range(VEC_LEN):
                    psb[i] += add[i]
                    pmb[i] += add[i]

    @staticmethod
    def _cost_state_row(u):
        cw = _num(u.get("cacheCreationInputTokens"))
        cw5 = _num(u.get("cacheCreationEphemeral5mInputTokens"))
        cw1h = _num(u.get("cacheCreationEphemeral1hInputTokens"))
        return (
            _num(u.get("costUSD")) - _num(u.get("webSearchRequests")) * WEB_SEARCH_COST,
            _num(u.get("outputTokens")),
            _num(u.get("inputTokens")),
            cw5,
            cw1h,
            max(cw - cw5 - cw1h, 0),   # older Claude Code: total only, no split
            _num(u.get("cacheReadInputTokens")),
        )

    def _line(self, raw, state):
        if not raw.strip():
            return
        try:
            entry = json.loads(raw)
        except ValueError:
            return
        if not isinstance(entry, dict):
            return
        if entry.get("type") == "cost-state" and isinstance(entry.get("modelUsage"), dict):
            # Claude Code's own running cost for this session, priced with the rates
            # built into *its* release — so it tracks Anthropic's current prices without
            # this tool ever making a request. Cumulative and last-one-wins per session,
            # which is why it's keyed by transcript rather than accumulated. Web search
            # bills per request, not per token, so it's taken out of the cost here: what
            # is kept is the cost of the tokens alone, which is all the buckets hold.
            # Checked before the timestamp guard below: these entries carry no
            # timestamp, so anything after that guard never sees them.
            self.cost_state[state[7]] = {
                model: self._cost_state_row(u)
                for model, u in entry["modelUsage"].items()
                if isinstance(u, dict)
            }
            return
        ts = parse_ts(entry.get("timestamp"))
        if ts is None:
            return
        project = state[6]
        cwd = entry.get("cwd")
        if cwd and self.projects.get(project, {}).get("label") != cwd:
            self.projects.setdefault(project, {"first_ts": ts})["label"] = cwd
        self.projects.setdefault(project, {"label": project, "first_ts": ts})
        self.projects[project]["first_ts"] = min(self.projects[project]["first_ts"], ts)
        if not state[5]:
            # First entry seen in this transcript file: mark it as a session start.
            self.events.append([ts, "session", None, project])
            state[5] = True
        msg = entry.get("message")
        if (
            entry.get("type") == "assistant"
            and isinstance(msg, dict)
            and isinstance(msg.get("usage"), dict)
            and msg.get("id")
        ):
            # One response is logged as one entry per content block (thinking, text,
            # tool_use), each carrying the response's final usage, so they only reach
            # the file once the response is complete. Count it once, spread from the
            # prompt/tool result that triggered it to its last block.
            model = msg.get("model") or "unknown"
            # Claude Code marks every entry belonging to a spawned subagent (Task tool)
            # `isSidechain: true`, whether it's inline in the main transcript (older
            # versions) or in its own file under <session>/subagents/ (current versions,
            # which _discover's rglob already picks up with no special-casing needed). A
            # subagent's context is a separate, disposable conversation that never shares
            # the main thread's history — mixing its points into the main thread's own
            # context-size-per-request chart made a healthy, steady conversation look like
            # it was sawing wildly between unrelated sizes. See CLAUDE.md.
            is_sub = bool(entry.get("isSidechain"))
            cost, premium = list_cost(model, msg["usage"], is_sub)
            vec = usage_vector(msg["usage"]) + (cost,)
            # Claude Code writes its own messages ("No response requested.", API errors,
            # "Login expired") as assistant entries with model "<synthetic>" and no
            # tokens at all — 5 of 5 in every transcript on this machine. It isn't a
            # model: counted as one it got a legend entry whose name the browser then
            # swallowed as an HTML tag, a colour slot, a zero-height point on the context
            # chart, and it could become the "latest request" and silence the context
            # hint. Such a message still ends the request in flight, so the activity
            # bookkeeping below applies to it; only the token/model accounting is skipped.
            # (Only when it really is empty: a synthetic message with tokens would be
            # dropped silently, so that case stays visible instead.)
            if not (model == SYNTHETIC_MODEL and not any(vec)):
                if model not in self.models:
                    self.models.append(model)
                self.model_first_ts[model] = min(self.model_first_ts.get(model, ts), ts)
                self.project_models.setdefault(project, set()).add(model)
                key = _model_key(model)
                self.premium[key] = max(self.premium.get(key, 1.0), premium)
                rec = self.msgs.get(msg["id"])
                if rec is None:
                    start = state[2] if state[2] and state[2] <= ts else ts - 1
                    start = max(start, ts - MAX_SPREAD)
                    self._spread(start, ts, vec, +1, model, project)
                    self.msgs[msg["id"]] = [start, ts, vec, model, project, is_sub]
                elif vec != rec[2] or ts > rec[1]:
                    self._spread(rec[0], rec[1], rec[2], -1, rec[3], rec[4])
                    rec[1] = min(max(ts, rec[1]), rec[0] + MAX_SPREAD)
                    rec[2] = vec
                    self._spread(rec[0], rec[1], vec, +1, rec[3], rec[4])
            self.last_activity = max(self.last_activity, ts)
            # Response landed: either Claude Code now runs the requested tool, or the turn is over.
            state[3] = "tool" if msg.get("stop_reason") == "tool_use" else None
            state[4] = ts
        elif entry.get("type") == "user":
            # Prompts and tool results mark when the next request was sent. Other entry
            # types (attachments, file history) carry out-of-order timestamps.
            state[2] = max(ts, state[2] or 0)
            kind = request_kind(msg)
            if kind == "interrupt":
                state[3] = None
            elif kind == "request":
                state[3], state[4] = "gen", ts   # a response is being generated right now
            text = message_text(msg) or ""
            cmd = CMD_RE.search(text)
            if cmd:
                name = cmd.group(1).lower()
                if name in ("model", "clear"):
                    self.events.append([ts, name, None, project])
            else:
                switched = MODEL_STDOUT_RE.search(text)
                if switched and self.events and self.events[-1][1] == "model" and ts - self.events[-1][0] < 5:
                    self.events[-1][2] = {"to": switched.group(1)}
        elif entry.get("type") == "system" and entry.get("subtype") == "compact_boundary":
            meta = entry.get("compactMetadata") or {}
            self.events.append([ts, "compact", {"pre": meta.get("preTokens"), "post": meta.get("postTokens")}, project])

    def _discover(self, now):
        cutoff = now - HISTORY_KEEP
        for ridx, root in enumerate(self.roots):
            try:
                paths = list(root.rglob("*.jsonl"))
            except OSError:
                continue
            for path in paths:
                if path in self.files:
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                # Untouched for longer than the history window: nothing to show, skip it.
                offset = st.st_size if st.st_mtime < cutoff else 0
                # One Claude Code project directory per distinct cwd; prefix with the root
                # index so two roots (e.g. native + WSL) can't collide on the same name.
                try:
                    project_dir = path.relative_to(root).parts[0]
                except (ValueError, IndexError):
                    project_dir = "unknown"
                project = f"{ridx}:{project_dir}"
                self.projects.setdefault(project, {"label": project_dir, "first_ts": st.st_mtime})
                # offset, partial line, last request time, activity ("gen"/"tool"/None),
                # since, session marked, project key, path, last modified
                self.files[path] = [offset, b"", None, None, 0.0, False, project, path, st.st_mtime]

    def poll(self):
        now = time.time()
        with self.lock:
            if now - self._last_discover >= 5:
                self._discover(now)
                self._last_discover = now
            for path, state in list(self.files.items()):
                try:
                    st = path.stat()
                except OSError:
                    del self.files[path]
                    continue
                size = st.st_size
                if size < state[0]:
                    state[0], state[1] = 0, b""   # rewritten; message ids prevent double counting
                if size == state[0]:
                    continue
                try:
                    with open(path, "rb") as fh:
                        fh.seek(state[0])
                        data = fh.read(size - state[0])
                except OSError:
                    continue
                state[0] += len(data)
                state[8] = st.st_mtime
                lines = (state[1] + data).split(b"\n")
                state[1] = lines.pop()
                for raw in lines:
                    self._line(raw, state)
            if now - self._last_prune >= 30:
                self._prune(now)
                self._last_prune = now

    def _prune(self, now):
        sec_cut = now - SEC_KEEP
        for k in [k for k in self.sec if k < sec_cut]:
            del self.sec[k]
            self.sec_model.pop(k, None)
            self.sec_pm.pop(k, None)
        min_cut = (now - HISTORY_KEEP) // 60
        for k in [k for k in self.minute if k < min_cut]:
            del self.minute[k]
            self.minute_model.pop(k, None)
            self.minute_pm.pop(k, None)
        cutoff = now - HISTORY_KEEP
        for k in [k for k, r in self.msgs.items() if r[1] < cutoff]:
            del self.msgs[k]
        self.events = [e for e in self.events if e[0] >= cutoff]
        # Sessions untouched for the whole retention window stop informing the price
        # calibration, the same as they stop informing the charts — otherwise a meter left
        # running for weeks would keep averaging in last month's rates after a price change.
        for path in [p for p in self.cost_state if p not in self.files or self.files[p][8] < cutoff]:
            del self.cost_state[path]
        # A model with no request left in the window drops out too, along with each
        # project's copy of it. This list only ever grew before, so a model you stopped
        # using last week kept its legend entry and — worse — its colour slot, pushing a
        # model you use today onto a colour someone else already had. Judged by the
        # message index, which is pruned to the same horizon as the buckets.
        live, live_pm = set(), {}
        for rec in self.msgs.values():
            live.add(rec[3])
            live_pm.setdefault(rec[4], set()).add(rec[3])
        self.models = [m for m in self.models if m in live]
        for m in [m for m in self.model_first_ts if m not in live]:
            del self.model_first_ts[m]
        self.project_models = {p: live_pm.get(p, set()) for p in self.project_models}

    def run(self, interval):
        while True:
            try:
                self.poll()
            except Exception as exc:  # keep the collector alive
                print(f"collector error: {exc}")
            time.sleep(interval)

    # --- queries ---------------------------------------------------------------

    def _rates(self):
        """Factor on the list price in each bucket's COST slot, for every priced model,
        plus where it came from: `({model key: factor}, {model key: note})`. Caller holds
        the lock.

        PRICING is only a seed. Claude Code prices each session with the rates compiled
        into its own release and writes the result to the transcript, so those records
        are a local, network-free feed of *current* pricing that updates whenever Claude
        Code does. For every model with enough history in them:

          - listed in PRICING: factor = (Claude Code's cost) / (the table's cost for the
            same tokens). One scalar can't fix a bucket whose token mix differs from the
            model's overall mix, so after a price change totals come out right and
            individual buckets approximately.

            The records total a whole session, so they don't say how much of it was
            billed at a premium (long prompts, fast mode, US inference — see list_cost),
            nor, from an older Claude Code, how cache writes split by lifetime. Where that
            matters the table's cost is a range, not a number: Claude Code's figure inside
            it means the table is consistent and is left alone ("range"), and outside it
            the factor is taken from the nearer end. Dividing by the base-rate cost
            instead would read Haiku 5.5's long-prompt tier as a price rise and then
            charge it twice, since each response's own cost already includes it.
          - not listed: derive the base input rate from Claude Code's cost outright,
            assuming PRICE_SHAPE. Without this a new model prices as $0 until someone
            edits the table.

        Anything else keeps its PRICING rates ("table"), i.e. nothing has checked them.
        Spans each session's whole life rather than the retention window; that is fine for
        a ratio, since numerator and denominator cover the same tokens."""
        totals = {}
        for usage in self.cost_state.values():
            for model, vals in usage.items():
                agg = totals.setdefault(_model_key(model), [0.0] * len(vals))
                for i, v in enumerate(vals):
                    agg[i] += v
        scales = {key: 1.0 for key in PRICING}
        notes = {key: {"source": "table"} for key in PRICING}
        for key, (theirs, out, inp, cw5, cw1h, cw_any, cr) in totals.items():
            if theirs <= 0:
                continue
            price = PRICING.get(key)
            if price:
                # A subagent file can be too old to have been read while its session's
                # records weren't, so a model's own long-prompt tier always counts.
                premium = max(self.premium.get(key, 1.0), price.get("long", (0, 1.0))[1])
                low = _token_cost(price, out, inp, cw5 + cw_any, cw1h, cr)
                high = _token_cost(price, out, inp, cw5, cw1h + cw_any, cr) * premium
                if theirs < CALIBRATE_MIN_USD or low <= 0:
                    continue
                if high > low * 1.001 and low * 0.97 <= theirs <= high * 1.03:
                    notes[key] = {"source": "range"}
                    continue
                factor = theirs / (low if theirs < low else high)
                scales[key] = factor
                notes[key] = {"source": "calibrated", "factor": factor}
            else:
                units = _token_cost(PRICE_SHAPE, out, inp, cw5, cw1h + cw_any, cr)
                if units <= 0:
                    continue
                scales[key] = theirs / units   # PRICE_SHAPE is per $1/MTok of base input
                notes[key] = {"source": "derived", "input_per_mtok": theirs / units}
        return scales, notes

    def snapshot(self, range_key, project_key=None):
        span, bucket = RANGES.get(range_key, RANGES["1h"])
        now = time.time()
        end = (int(now) // bucket + 1) * bucket
        start = end - span
        n = span // bucket
        series = [[0.0] * n for _ in FIELDS]
        midnight_dt = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        midnight = midnight_dt.timestamp()
        # Cumulative charts are running totals from a fixed origin, so every range agrees.
        anchor = (midnight_dt - timedelta(days=CUM_DAYS)).timestamp()
        minute_start = start // 60 * 60
        today = [0.0] * 5
        cum_base = [0.0] * 5
        cost_cum_base = 0.0
        cache15_cw = cache15_cr = 0.0
        with self.lock:
            rates, rate_notes = self._rates()
            # A selected project scopes everything to the project/model bucket (which
            # carries both dimensions); no filter uses the plain totals as before.
            proj = project_key if project_key in self.projects else None
            if proj is None:
                sec_all, minute_all = self.sec, self.minute
                sec_model_all, minute_model_all = self.sec_model, self.minute_model
            else:
                sec_all = {k: _sum_models(v.get(proj)) for k, v in self.sec_pm.items() if proj in v}
                minute_all = {k: _sum_models(v.get(proj)) for k, v in self.minute_pm.items() if proj in v}
                sec_model_all = {k: v.get(proj, {}) for k, v in self.sec_pm.items() if proj in v}
                minute_model_all = {k: v.get(proj, {}) for k, v in self.minute_pm.items() if proj in v}
            # Cost only needs the model dimension (rate varies by model, not by token
            # type within a model), so it's derived from the *_model sources rather than
            # tracked as its own bucket family.
            msource_all = sec_model_all if bucket < 60 else minute_model_all
            if bucket < 60:
                source, unit, lo, hi = sec_all, 1, start, end
            else:
                source, unit, lo, hi = minute_all, 60, start // 60, end // 60
            for key in range(lo, hi):
                b = source.get(key)
                if b:
                    idx = (key * unit - start) // bucket
                    for i in range(5):
                        series[i][idx] += b[i]
            for key, b in minute_all.items():
                t = key * 60
                mb = minute_model_all.get(key)
                if t >= midnight:
                    for i in range(5):
                        today[i] += b[i]
                if anchor <= t < minute_start:
                    for i in range(5):
                        cum_base[i] += b[i]
                    cost_cum_base += _bucket_cost(mb, rates)
                if t >= now - 900:
                    # Cache write vs. cache read over a short, fixed recent window — a
                    # cache-churn hint (see CLAUDE.md) rather than a scoped chart series,
                    # so it doesn't need to track its own bucket range independently.
                    cache15_cw += b[3]
                    cache15_cr += b[4]
            for t in range(minute_start, start):  # partial minute before a 1 s / 5 s / 10 s range
                b = sec_all.get(t)
                if b:
                    for i in range(5):
                        cum_base[i] += b[i]
                    cost_cum_base += _bucket_cost(sec_model_all.get(t), rates)
            # Per-model output/input rate, and estimated cost, same bucketing as above.
            series_model = {}
            cost_series = [0.0] * n
            for key in range(lo, hi):
                mb = msource_all.get(key)
                if not mb:
                    continue
                idx = (key * unit - start) // bucket
                for model, vec in mb.items():
                    sm = series_model.setdefault(model, {"out": [0.0] * n, "in": [0.0] * n})
                    sm["out"][idx] += vec[0] + vec[1]
                    sm["in"][idx] += vec[2] + vec[3] + vec[4]
                cost_series[idx] += _bucket_cost(mb, rates)
            # One point per API request: total prompt size (fresh + cache write + cache read).
            # `sub` marks a subagent's own request so the frontend can tell it apart from
            # the main thread's — see the `is_sub` comment in `_line` for why that matters.
            requests = sorted(
                (
                    {
                        "t": round(rec[1], 1), "ctx": round(rec[2][2] + rec[2][3] + rec[2][4]),
                        "model": rec[3], "sub": rec[5],
                    }
                    for rec in self.msgs.values()
                    if start <= rec[1] <= now + 1 and (proj is None or rec[4] == proj)
                ),
                key=lambda r: r["t"],
            )
            # The newest MAIN-THREAD request overall, regardless of the selected range — the
            # context hint is about "how big is my own conversation's context right now".
            # `requests` above is range-scoped (empty on 1m/15m once you've paused), and a
            # subagent is excluded here for the same reason it's marked in `requests`: its
            # context has nothing to do with the main thread's, and during heavy parallel
            # subagent use one of them is often the single most recent message overall.
            newest = None
            largest = {}   # model key -> biggest main-thread prompt in the history window
            for rec in self.msgs.values():
                if rec[5]:
                    continue
                ctx = rec[2][2] + rec[2][3] + rec[2][4]
                key = _model_key(rec[3])
                largest[key] = max(largest.get(key, 0), ctx)
                if (proj is None or rec[4] == proj) and (newest is None or rec[1] > newest[1]):
                    newest = rec
            # How each visible model got its price (see _rates), so the cost card can say
            # so instead of quietly showing a figure that was adjusted. Keyed by the ids
            # the dashboard actually sees, so a dated id resolves too.
            models_in_scope = self.project_models.get(proj, self.models) if proj else self.models
            model_order = sorted(self.models, key=lambda m: self.model_first_ts.get(m, 0))
            pricing = {}
            for m in models_in_scope:
                note = rate_notes.get(_model_key(m))
                if note:
                    pricing[m] = {
                        k: round(v, 4) if isinstance(v, float) else v for k, v in note.items()
                    }

            # Keyed by the ids the dashboard actually sees, so a dated id resolves too.
            context_limits = {
                m: CONTEXT_LIMITS[_model_key(m)] for m in self.models if _model_key(m) in CONTEXT_LIMITS
            }
            # Only where compaction is the nearer limit, and not for a model that has already
            # gone past it — that one is running with a larger window than the default.
            compact_windows = {}
            for m, limit in context_limits.items():
                key = _model_key(m)
                window = AUTO_COMPACT_OVERRIDES.get(key, AUTO_COMPACT_WINDOW)
                if window < limit and largest.get(key, 0) <= window:
                    compact_windows[m] = window
            latest_request = newest and {
                "t": round(newest[1], 1),
                "ctx": round(newest[2][2] + newest[2][3] + newest[2][4]),
                "model": newest[3],
            }

            def events_in(lo, hi):
                return sorted(
                    (
                        {"t": e[0], "kind": e[1], "extra": e[2]}
                        for e in self.events
                        if lo <= e[0] <= hi and (proj is None or e[3] == proj)
                    ),
                    key=lambda e: e["t"],
                )
            events = events_in(start, now + 1)
            activity = [
                {"kind": st[3], "since": st[4]}
                for st in self.files.values()
                if st[3] and now - st[4] < (MAX_SPREAD if st[3] == "gen" else TOOL_STALE)
                and (proj is None or st[6] == proj)
            ]
            payload = {
                "user": USER,
                "now": now,
                "start": start,
                "bucket": bucket,
                "range": range_key if range_key in RANGES else "1h",
                "series": {f: [round(max(v, 0.0), 2) for v in series[i]] for i, f in enumerate(FIELDS)},
                "today": {f: round(max(today[i], 0.0)) for i, f in enumerate(FIELDS)},
                "cum_base": {f: round(max(cum_base[i], 0.0), 2) for i, f in enumerate(FIELDS)},
                "cum_anchor": anchor,
                # Estimated equivalent pay-as-you-go API cost — not a real charge on a
                # flat subscription. See PRICING / Meter._rates for the rates and their source.
                "cost_series": [round(max(v, 0.0), 4) for v in cost_series],
                "cost_cum_base": round(max(cost_cum_base, 0.0), 4),
                "subscription_price": self.subscription_price,
                "pricing": pricing,
                "context_limits": context_limits,
                "compact_windows": compact_windows,
                "cache15m": {"cw": round(max(cache15_cw, 0.0)), "cr": round(max(cache15_cr, 0.0))},
                # `models` is what the selected project used; `model_order` is every live
                # model, first-used order — display order only, not colour (see
                # `model_colors`), so it keeps a project-filter-stable listing whichever
                # project is selected — an index into the scoped list moved it whenever the
                # filter did.
                "models": [m for m in model_order if m in models_in_scope],
                "model_order": model_order,
                # A model's colour slot (index into the dashboard's --m1..--m5), fixed by
                # model line via MODEL_COLOR_SLOT rather than derived from model_order — see
                # that table's comment for why. null means "no slot of its own", grey.
                "model_colors": _color_slots(self.models),
                "series_model": {
                    m: {"out": [round(v, 2) for v in s["out"]], "in": [round(v, 2) for v in s["in"]]}
                    for m, s in series_model.items()
                },
                "requests": requests,
                "latest_request": latest_request,
                "events": events,
                "activity": activity,
                "last_activity": self.last_activity,
                "active": now - self.last_activity < ACTIVE_SECONDS,
                "files": len(self.files),
                "project": proj,
                "projects": sorted(
                    (
                        {"key": key, "label": info["label"]}
                        for key, info in self.projects.items()
                    ),
                    key=lambda p: p["label"].lower(),
                ),
            }
        return payload


class Handler(BaseHTTPRequestHandler):
    meter = None

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            try:
                body = (HERE / "dashboard.html").read_bytes()
            except OSError:
                return self._send(500, b"dashboard.html missing", "text/plain")
            return self._send(200, body, "text/html; charset=utf-8")
        if url.path == "/api/data":
            qs = parse_qs(url.query)
            key = qs.get("range", ["1h"])[0]
            project = qs.get("project", [None])[0]
            body = json.dumps(self.meter.snapshot(key, project), separators=(",", ":")).encode()
            return self._send(200, body, "application/json")
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        url = urlparse(self.path)
        # A browser attaches Origin to every cross-site POST, and a "simple" one (e.g.
        # Content-Type: text/plain) is delivered without a preflight the server could
        # refuse — so without this check, any page you happen to have open could make
        # this endpoint spawn a WSL process. A missing Origin is a non-browser caller
        # (curl, a script), which was never the exposure.
        if self.headers.get("Origin") and not self._cors_origin():
            return self._send(403, b"cross-origin request refused", "text/plain")
        if url.path == "/api/launch-remote":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                req = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                req = {}
            try:
                port = int(req.get("port", 8766))
            except (TypeError, ValueError):
                return self._send(400, json.dumps({"ok": False, "message": "bad port"}).encode(), "application/json")
            result = launch_remote(port, confirm=bool(req.get("confirm")))
            body = json.dumps(result).encode()
            return self._send(200 if result["ok"] else 500, body, "application/json")
        if url.path == "/api/update":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                req = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                req = {}
            result = git_update(confirm=bool(req.get("confirm")))
            body = json.dumps(result).encode()
            return self._send(200 if result["ok"] else 500, body, "application/json")
        self._send(404, b"not found", "text/plain")

    def _cors_origin(self):
        """The request's Origin if it's another meter's page on this machine, else None."""
        origin = self.headers.get("Origin")
        return origin if origin and LOCAL_ORIGIN_RE.match(origin) else None

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # Lets a dashboard served by one meter (e.g. native Windows) fetch /api/data from
        # another meter on a different port (e.g. one running inside WSL) for the Local/
        # Remote source toggle, without either meter polling the other's filesystem.
        # Scoped to loopback origins rather than "*": this data includes every project
        # path you work in, and "*" handed it to any site you happened to have open.
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def default_projects_dir():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "projects")


def current_user():
    try:
        return getpass.getuser()
    except (KeyError, OSError):  # e.g. a container UID with no passwd entry
        return os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"


USER = current_user()


def _win_to_wsl_path(path):
    """`C:\\Users\\me\\...\\token_meter.py` -> `/mnt/c/Users/me/.../token_meter.py`."""
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", str(path))
    if not m:
        return None
    drive, rest = m.group(1).lower(), m.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def _already_listening(port, timeout=1.0):
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/data?range=1m", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def launch_remote(port, confirm=False):
    """Start a second `token_meter.py` inside WSL, for the dashboard's Remote toggle.

    Only makes sense from the Windows side: WSL already sees its own native
    ~/.claude/projects, so this is purely "spin up the WSL counterpart on demand"
    rather than anything symmetric. Runs the same script this process is running
    (translated to its /mnt/<drive>/... path), so it always matches this checkout.

    `confirm=False` (the default) is a dry run: it reports what *would* run, without
    running it, so the dashboard can show the exact command in a confirm dialog
    before the caller comes back with `confirm=True` to actually launch it."""
    if platform.system() != "Windows":
        return {"ok": False, "message": "Launching a WSL meter is only supported when this meter runs on Windows."}
    if not (shutil.which("wsl.exe") or shutil.which("wsl")):
        return {"ok": False, "message": "wsl.exe not found on PATH."}
    if _already_listening(port):
        # Distinguish "we started this and it's still alive" (safe to claim/clean up
        # on our own exit) from "something else is answering there" (someone's own
        # WSL session, or a leftover from before this process restarted — leave it
        # alone either way, but the dashboard can say which it is).
        return {"ok": True, "message": "already running", "running": True, "launched_by_us": port in _launched_remote_ports}
    wsl_path = _win_to_wsl_path((HERE / "token_meter.py").resolve())
    if not wsl_path:
        return {"ok": False, "message": "Could not translate this script's path to a WSL path (not on a drive letter?)."}
    command = ["wsl.exe", "-e", "python3", wsl_path, "--port", str(port), "--no-browser"]
    if not confirm:
        return {"ok": True, "message": "ready", "running": False, "command": command}
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError as exc:
        return {"ok": False, "message": f"Failed to launch: {exc}"}
    # Remember it so this process's own shutdown (Ctrl+C, atexit) can stop it too —
    # `wsl.exe -e ...` detaches once launched, so a plain Ctrl+C here otherwise leaves
    # the WSL-side python3 running forever, invisible from the Windows side.
    _launched_remote_ports.add(port)
    return {"ok": True, "message": "launching", "running": False, "command": command}


def git_update(confirm=False):
    """`git pull --ff-only` this checkout, for the dashboard's Update button.

    Same two-call shape as launch_remote: `confirm=False` (the default) is a dry run
    reporting the exact command without running it, so the dashboard can show it in a
    confirm dialog before calling back with `confirm=True`. `--ff-only` matches how
    this repo is otherwise kept (see CLAUDE.md) rather than risking a merge commit in
    someone's working checkout.

    This exists mainly so a released model this build doesn't know the name of yet
    (a new PRICING/CONTEXT_LIMITS/MODEL_COLOR_SLOT entry, or a fix to how an existing
    one is priced) reaches you without editing files by hand — the pricing side of that
    is normally unnecessary on its own (an unlisted model is still priced correctly
    from Claude Code's own cost records, see Meter._rates), but a new entry can still
    add a fixed colour slot or a context-window limit that calibration alone can't."""
    if not shutil.which("git"):
        return {"ok": False, "message": "git not found on PATH."}
    if not (HERE / ".git").is_dir():
        return {"ok": False, "message": f"{HERE} is not a git checkout."}
    command = ["git", "-C", str(HERE), "pull", "--ff-only"]
    if not confirm:
        return {"ok": True, "message": "ready", "command": command}
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "message": f"Failed to run git pull: {exc}"}
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        return {"ok": False, "message": output.strip() or "git pull failed", "command": command}
    return {
        "ok": True,
        "message": output.strip(),
        "command": command,
        "changed": "Already up to date" not in output,
    }


_launched_remote_ports = set()   # ports this process itself launched a WSL meter on


def stop_launched_remotes():
    for port in list(_launched_remote_ports):
        try:
            # Matches this exact invocation (script + port), so it can't catch an
            # unrelated meter someone started by hand on a different port.
            subprocess.run(
                ["wsl.exe", "-e", "pkill", "-f", f"token_meter.py --port {port} "],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        _launched_remote_ports.discard(port)


def main():
    parser = argparse.ArgumentParser(description="Live Claude Code token meter")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--projects",
        action="append",
        help="Claude Code projects folder (repeatable, e.g. to add a WSL "
        "\\\\wsl.localhost\\<distro>\\home\\<user>\\.claude\\projects path alongside the "
        "native one); defaults to the local ~/.claude/projects",
    )
    parser.add_argument("--interval", type=float, default=1.0, help="transcript poll interval (s)")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--subscription-price", type=float, default=22.0,
        help="reference line ($) on the estimated-cost chart, e.g. your monthly Claude "
        "subscription price — for comparison only, not a real budget (default: 22)",
    )
    args = parser.parse_args()
    roots = args.projects or [default_projects_dir()]

    meter = Meter(roots, subscription_price=args.subscription_price)
    started = time.time()
    meter.poll()  # initial backfill of the history window
    print(f"Scanned {len(meter.files)} transcripts in {time.time() - started:.2f}s ({', '.join(roots)})")
    threading.Thread(target=meter.run, args=(args.interval,), daemon=True).start()

    Handler.meter = meter
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"Token meter for {USER}: {url}  (Ctrl+C to stop)")
    # Also stop any WSL meter this process itself launched via the Remote toggle —
    # atexit covers Ctrl+C, a normal return, and an unhandled exception alike.
    atexit.register(stop_launched_remotes)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
