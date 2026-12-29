"""Usage-aware subscription router: pure decision logic (docs/router.md).

Decides which subscription (T3 provider instance / billed quota bucket) should take a new agent session or rescue a
failed thread. Pure functions only; all I/O lives in sbrouterusage.py, sbroutermoves.py and sbplace.py.

Core formula:
  lasts(s, w) = left_w * size_w / (max(measured_burn, agents * a) + recent_starts * a + a)
  fits(s)     = all known windows satisfy:
                  lasts(s, w) >= min(time_until_reset_w, HORIZON_H)
                  and left_w * size_w >= FIRST_REQ_UNITS
  score(s)    = lasts(s, longest_window) / max(time_until_reset_longest, RESET_FLOOR_H) * pref_weight
  choose      = among those that fit: highest score;
                none fits: eligible (non-refused) subscription whose shortest window lasts longest, with warning.

Refusals always override percentages, scoped per model, account or organisation.
Stdlib only.
"""

import json
import os

HORIZON_H = 2.0            # minimum runway expected on weekly/day windows (or until reset if sooner)
SHORT_HORIZON_H = 1.0      # minimum runway expected on 5h windows (a full 1x plan with 1 agent lasts 1.25h -> fits)
RESET_FLOOR_H = 1.0        # floor on reset time in score denominator so an imminent reset can't dominate everything
DEFAULT_AGENT_BURN = 0.05  # default units/hour per active agent before learned burn replaces it
SHORT_WINDOW_SHARE = 0.125 # default 5-hour window size as a share of a weekly plan (1/8)
SHORT_LOW_FRAC = 0.15      # below 15% left on a 5h window: demote so healthy subscriptions take new work first
SHORT_TAPER_FRAC = 0.30    # below 30% left on a 5h window: taper score smoothly before hitting the 5h wall
PROXY_WEIGHT = 0.85        # slight preference for direct subscriptions over opaque proxies (preserves native caches)
FIRST_REQ_UNITS = 0.005    # minimum remaining units needed to cover a first request (~6 min of agent work)
FRESH_MAX_S = 900          # readings under 15 min are taken as fact
STALE_MAX_S = 3600         # readings 15-60 min are extrapolated; older than 60 min count as unknown
UNKNOWN_COOLDOWN_S = 600   # an unknown subscription gets at most one trial start every 10 min
START_FULL_S = 600         # recent starts count at full weight for 10 min...
START_GONE_S = 1800        # ...and fade linearly to 0 by 30 min
REFUSAL_WINDOW_S = 900     # 3 refusals in 15 min without a success trigger growing backoff
REFUSAL_BACKOFF_S = (900, 1800, 3600)  # 15 min, 30 min, 60 min
TRANSIENT_MIN_S = 600      # 5xx/529 ignored unless persisting at least 10 min
DEFAULT_WINDOW_H = {"5h": 5.0, "day": 24.0, "week": 168.0, "month": 720.0}
WINDOW_ORDER = {"5h": 1, "day": 2, "week": 3, "month": 4}
PREFS = ("normal", "prefer", "reserve", "never")
PREF_WEIGHT = {"normal": 1.0, "prefer": 2.0, "reserve": 1.0, "never": 0.0}
BILLING_MODES = ("subscription", "proxy", "api_key", "unknown")
ROLE_DOWNGRADE = {"research", "test"}


def load_model_table(path=None):
    """Load share/models.json (or a custom path); returns a safe empty table on error."""
    if path is None:
        here = os.path.dirname(os.path.realpath(__file__))
        path = os.path.join(os.path.dirname(here), "share", "models.json")
    try:
        with open(path) as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("models"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"v": 1, "tiers": ["top", "strong", "fast"], "plan_units": {"default": 1.0}, "models": {}}


def model_info(model, table):
    """Match a model slug against share/models.json by longest prefix; None if unknown."""
    m = str(model or "").strip().lower()
    if not m:
        return None
    models = (table or {}).get("models") or {}
    best = None
    for prefix, info in models.items():
        p = str(prefix).lower()
        if m == p or m.startswith(p + "-") or m.startswith(p + ".") or m.startswith(p + " "):
            if best is None or len(p) > len(best[0]):
                best = (p, info)
    return dict(best[1], family=best[0]) if best else None


# Some plans also resell other companies' models from a small quota of their own. The router uses a plan only for its own
# company's models; Claude and GPT work goes to a Claude or ChatGPT sign-in, or waits for one.
OWN_MODELS = {"antigravity": ("gemini",)}


def serves(driver, model):
    """Whether the router may use this driver's plan for `model`. No model named: yes, its default is its own."""
    own, m = OWN_MODELS.get(str(driver or "")), str(model or "").strip().lower()
    return not own or not m or m.startswith(own)


def compatible_models(model, table, role="", plan_mode=False):
    """Families in `table` allowed as a fallback when `model` runs out: same tier (or one lower for research/test),
    never upward, and respecting plan_mode capability. Unknown models return only themselves."""
    info = model_info(model, table)
    if not info:
        return []
    tiers = list((table or {}).get("tiers") or ["top", "strong", "fast"])
    try:
        idx = tiers.index(info.get("tier"))
    except ValueError:
        return [info["family"]]
    allowed = {tiers[idx]}
    if str(role or "").lower() in ROLE_DOWNGRADE and idx + 1 < len(tiers):
        allowed.add(tiers[idx + 1])
    out = []
    for fam, v in sorted(((table or {}).get("models") or {}).items()):
        if not isinstance(v, dict) or v.get("tier") not in allowed:
            continue
        if plan_mode and not v.get("plan_mode"):
            continue
        out.append(fam)
    return out


def default_model_for_driver(driver, table=None, prefer_families=(), plan_mode=False):
    """Concrete model slug for `driver` from share/models.json (never a bare prefix)."""
    table = table or load_model_table()
    models = (table or {}).get("models") or {}
    tiers = list((table or {}).get("tiers") or ["top", "strong", "fast"])
    for fam in prefer_families or ():
        v = models.get(fam)
        if isinstance(v, dict) and v.get("provider") == driver and (not plan_mode or v.get("plan_mode")):
            return str(v.get("default_model") or fam)
    candidates = []
    for fam, v in sorted(models.items()):
        if not isinstance(v, dict) or v.get("provider") != driver or not serves(driver, v.get("default_model") or fam):
            continue
        if plan_mode and not v.get("plan_mode"):
            continue
        try:
            rank = tiers.index(v.get("tier"))
        except ValueError:
            rank = len(tiers)
        candidates.append((rank, fam, str(v.get("default_model") or fam)))
    if not candidates:
        return ""
    candidates.sort()
    return candidates[0][2]


# ---------- recent starts and burn ----------

def recent_starts_weight(starts, now, counted_before=0.0):
    """Sum of fading weights for recent starts on one subscription.

    starts: [{"ts": epoch, "n": 1, ...}].
    counted_before: starts recorded at or before this timestamp that are already reflected in live `agents` can be
    excluded by callers passing `counted_before` so an active agent is not charged twice.
    """
    total = 0.0
    for e in starts or ():
        if not isinstance(e, dict):
            continue
        ts = float(e.get("ts") or 0)
        if counted_before and ts <= counted_before:
            continue
        age = now - ts
        if not -60.0 < age < START_GONE_S:
            continue
        w = 1.0 if age <= START_FULL_S else (START_GONE_S - age) / (START_GONE_S - START_FULL_S)
        total += w * float(e.get("n") or 1)
    return total


def effective_burn(measured_burn, agents, recent_starts, a=DEFAULT_AGENT_BURN, extra=1.0):
    """Expected burn (units/hour) including existing load, recent uncounted starts, and the candidate (+extra*a)."""
    base = max(max(0.0, float(measured_burn or 0.0)), max(0.0, float(agents or 0.0)) * a)
    return max(1e-9, base + max(0.0, float(recent_starts or 0.0)) * a + max(0.0, float(extra)) * a)


def window_size(window, plan_units):
    """Units represented by 100% of `window`."""
    if window.get("size") is not None:
        return max(0.0, float(window["size"]))
    units = max(0.0, float(plan_units or 1.0))
    kind = str(window.get("kind") or "week")
    if kind == "5h":
        return units * SHORT_WINDOW_SHARE
    if kind == "day":
        return units / 7.0
    if kind == "month":
        return units * 4.0
    return units


def window_remaining(window, burn, now, plan_units):
    """Effective remaining fraction (0..1) of `window` at `now`, or None when stale/future/reset."""
    if not isinstance(window, dict) or window.get("left") is None:
        return None
    read_at = float(window.get("read_at") or 0)
    if read_at > now + 60:
        return None  # future clock jump: drop reading
    resets_at = float(window.get("resets_at") or 0)
    if resets_at and read_at < resets_at <= now:
        return None  # window already reset since this reading was taken
    age = max(0.0, now - read_at) if read_at else 0.0
    if read_at and age > STALE_MAX_S:
        return None
    left = max(0.0, min(1.0, float(window["left"])))
    if age > FRESH_MAX_S:
        sz = window_size(window, plan_units)
        if sz > 0:
            left = max(0.0, left - (max(0.0, float(burn or 0.0)) * (age / 3600.0)) / sz)
    return left


# ---------- refusal state machine (scoped: model, account, org) ----------

def _scope_matches(entry, model):
    scope = str(entry.get("scope") or "account")
    if scope in ("account", "org"):
        return True
    if scope == "model":
        em = str(entry.get("model") or "").strip().lower()
        m = str(model or "").strip().lower()
        if not em:
            return True
        if not m:
            # Unspecified model should not be blocked by a single model-scoped quota refusal.
            return False
        return em == m
    return True


def refusal_state(sub, now, model=""):
    """(state, reason, until) for `sub` at `now` for `model`. Refusals override percentages."""
    refs = sub.get("refusal_state") if isinstance(sub.get("refusal_state"), dict) else {}
    # 1. dead (401, or 403 plan ended / payment past due)
    for e in refs.get("dead") or ():
        if isinstance(e, dict) and _scope_matches(e, model):
            return "dead", str(e.get("reason") or "account unavailable"), 0
    # 2. disabled model (400 unknown provider for model)
    mlow = str(model or "").strip().lower()
    if mlow and mlow in {str(x).lower() for x in (refs.get("disabled_models") or ())}:
        return "disabled", f"model {model} not supported on this subscription", 0
    # 3. out (402 / weekly 429 / 0% left until reset)
    out_until, out_why = 0.0, ""
    for e in refs.get("out") or ():
        if isinstance(e, dict) and _scope_matches(e, model):
            u = float(e.get("until") or 0)
            if u > now and u > out_until:
                out_until, out_why = u, str(e.get("reason") or "quota exhausted")
    if out_until > now:
        return "out", out_why, int(out_until)
    # 4. short (429 retry_after or escalating 3-in-15m backoff)
    short_until, short_why = 0.0, ""
    for e in refs.get("short") or ():
        if isinstance(e, dict) and _scope_matches(e, model):
            u = float(e.get("until") or 0)
            if u > now and u > short_until:
                short_until, short_why = u, str(e.get("reason") or "rate limited")
    if short_until > now:
        return "short", short_why, int(short_until)
    # 5. persistent 5xx/529 (>= TRANSIENT_MIN_S)
    tr = refs.get("transient") if isinstance(refs.get("transient"), dict) else {}
    if tr.get("since") and tr.get("until") and float(tr["until"]) > now and now - float(tr["since"]) >= TRANSIENT_MIN_S:
        return "short", str(tr.get("reason") or "provider errors"), int(tr["until"])
    return "ok", "", 0


def record_refusal(sub, status, now, model="", retry_after=0, reset_at=0, scope="account", reason="", weekly=False):
    """Return a copy of `sub` with one refusal recorded according to the status code and scope."""
    out = json.loads(json.dumps(sub))
    refs = out.setdefault("refusal_state", {})
    status = int(status or 0)
    rlow = str(reason or "").lower()
    if status == 401 or (status == 403 and any(w in rlow for w in ("plan", "payment", "past due", "ended", "suspended", "billing"))):
        dead = [e for e in refs.get("dead") or () if not (e.get("scope") == scope and e.get("model") == model)]
        dead.append({"scope": scope, "model": model, "at": int(now), "reason": reason or f"HTTP {status}"})
        refs["dead"] = dead
        return out
    if status == 400 and "unknown provider" in rlow and model:
        dm = list(refs.get("disabled_models") or ())
        if model not in dm:
            dm.append(model)
        refs["disabled_models"] = dm
        return out
    if status == 402 or (status == 429 and weekly):
        until = float(reset_at) if reset_at and float(reset_at) > now else now + 3600
        items = [e for e in refs.get("out") or () if float(e.get("until") or 0) > now]
        items.append({"scope": scope, "model": model, "until": int(until), "reason": reason or f"HTTP {status}"})
        refs["out"] = items
        return out
    if status == 429:
        hist = [t for t in refs.get("recent_429") or () if 0 <= now - float(t) <= REFUSAL_WINDOW_S]
        hist.append(int(now))
        refs["recent_429"] = hist[-20:]
        level = int(refs.get("backoff_level") or 0)
        if len(hist) >= 3:
            pause = REFUSAL_BACKOFF_S[min(level, len(REFUSAL_BACKOFF_S) - 1)]
            refs["backoff_level"] = min(level + 1, len(REFUSAL_BACKOFF_S) - 1)
            until = max(now + float(retry_after or 0), now + pause)
        else:
            until = now + max(60.0, float(retry_after or 60.0))
        items = [e for e in refs.get("short") or () if float(e.get("until") or 0) > now]
        items.append({"scope": scope, "model": model, "until": int(until), "reason": reason or "rate limited (429)"})
        refs["short"] = items
        return out
    if status >= 500 or status == 529:
        tr = refs.get("transient") if isinstance(refs.get("transient"), dict) else {}
        since = float(tr.get("since") or 0)
        if not since or now - float(tr.get("last") or 0) > TRANSIENT_MIN_S * 2:
            since = now
        refs["transient"] = {"since": int(since), "last": int(now), "until": int(now + 300),
                             "reason": reason or f"HTTP {status}"}
        return out
    return out


def record_success(sub, now, model="", good_usage=False):
    """Clear short/transient refusals on a successful request (and `dead` only if `good_usage` is also confirmed)."""
    out = json.loads(json.dumps(sub))
    refs = out.get("refusal_state")
    if not isinstance(refs, dict):
        return out
    refs.pop("recent_429", None)
    refs.pop("backoff_level", None)
    refs.pop("transient", None)
    if "short" in refs:
        refs["short"] = [e for e in refs["short"] if not _scope_matches(e, model)]
    if good_usage and "dead" in refs:
        refs["dead"] = [e for e in refs["dead"] if not _scope_matches(e, model)]
    out["last_ok"] = int(now)
    return out


# ---------- evaluation and selection ----------

def evaluate(sub, now, model="", a=DEFAULT_AGENT_BURN, recent_starts=0.0, weight=1.0,
             allow_api_billing=False, allow_unverified_billing=False):
    """Evaluate one subscription at `now` for one additional agent (or `weight` agents). Returns a structured dict.

    Fails closed on billing mode: never selects pay-per-token API-key instances unless `allow_api_billing=True`,
    and skips unverified/missing billing unless `allow_unverified_billing=True`.
    """
    sid = str(sub.get("id") or "")
    label = str(sub.get("label") or sid)
    pref = str(sub.get("preference") or "normal")
    if pref not in PREFS:
        pref = "normal"
    billing = str(sub.get("billing") or "unknown").strip().lower()
    if billing not in BILLING_MODES:
        billing = "unknown"
    plan_units = float(sub.get("plan_units") or 1.0)
    agents = float(sub.get("agents") or 0.0)
    measured = float(sub.get("burn") or 0.0)
    burn_with_new = effective_burn(measured, agents, recent_starts, a=a, extra=max(0.1, float(weight or 1.0)))
    ref_state, ref_why, ref_until = refusal_state(sub, now, model)
    base = {"id": sid, "label": label, "preference": pref, "billing": billing, "agents": int(agents),
            "recent_starts": round(float(recent_starts), 2), "plan_units": plan_units,
            "state": ref_state, "refusal_reason": ref_why, "until": ref_until,
            "fits": False, "unknown": False, "score": 0.0, "min_lasts_h": 0.0,
            "longest_lasts_h": 0.0, "longest_reset_h": 0.0, "windows": [], "why": ""}
    if pref == "never":
        return dict(base, state="never", why="excluded by preference")
    if billing == "api_key" and not allow_api_billing:
        return dict(base, state="paid_api", why="pay-per-token API key (excluded from automatic routing)")
    if billing == "unknown" and not allow_unverified_billing:
        return dict(base, state="unverified_billing", why="billing mode unverified (skipped)")
    if ref_state != "ok":
        return dict(base, why=ref_why or ref_state)

    win_results = []
    for w in sub.get("windows") or ():
        rem = window_remaining(w, max(measured, agents * a), now, plan_units)
        if rem is None:
            continue
        kind = str(w.get("kind") or "week")
        sz = window_size(w, plan_units)
        left_units = rem * sz
        lasts_h = left_units / burn_with_new if burn_with_new > 0 else 0.0
        resets_at = float(w.get("resets_at") or 0)
        reset_h = max(0.0, (resets_at - now) / 3600.0) if resets_at > now else DEFAULT_WINDOW_H.get(kind, 168.0)
        horizon = SHORT_HORIZON_H if kind == "5h" else HORIZON_H
        needed_h = min(reset_h, horizon) if resets_at > now else horizon
        has_first_req = left_units >= FIRST_REQ_UNITS
        short_ok = kind != "5h" or rem >= SHORT_LOW_FRAC
        w_fits = has_first_req and short_ok and lasts_h >= needed_h
        win_results.append({"kind": kind, "left": round(rem, 4), "size": sz, "left_units": left_units,
                            "lasts_h": lasts_h, "reset_h": reset_h, "resets_at": int(resets_at),
                            "has_first_req": has_first_req, "short_ok": short_ok, "fits": w_fits})

    if not win_results:
        return dict(base, state="unknown", unknown=True, why="usage unknown")

    # 0% left on any window -> out until that window's reset
    zero = [w for w in win_results if w["left"] <= 0.0]
    if zero:
        z = max(zero, key=lambda x: x["reset_h"])
        return dict(base, state="out", until=z["resets_at"], windows=win_results,
                    why=f"{z['kind']} window used up")

    all_fit = all(w["fits"] for w in win_results)
    shortest = min(win_results, key=lambda x: x["lasts_h"])
    longest = max(win_results, key=lambda x: (WINDOW_ORDER.get(x["kind"], 3), x["size"]))
    # Taper score smoothly when the 5-hour window drops below 30%, so work shifts before hitting the 5h wall.
    short_wins = [w for w in win_results if w["kind"] == "5h"]
    short_factor = min(1.0, min(w["left"] for w in short_wins) / SHORT_TAPER_FRAC) if short_wins else 1.0
    proxy_factor = PROXY_WEIGHT if billing == "proxy" and pref != "prefer" else 1.0
    score = (longest["lasts_h"] / max(longest["reset_h"], RESET_FLOOR_H)) * PREF_WEIGHT[pref] * short_factor * proxy_factor
    low_short = next((w for w in win_results if not w["short_ok"]), None)
    why = (f"lasts {fmt_hours(shortest['lasts_h'])}" if all_fit else
           f"{shortest['kind']} window too low for a request" if not shortest["has_first_req"] else
           f"5h window low ({int(round(low_short['left'] * 100))}% left)" if low_short else
           f"lasts only {fmt_hours(shortest['lasts_h'])} with {int(agents)} active")
    return dict(base, state="ok", fits=all_fit, score=score, min_lasts_h=shortest["lasts_h"],
                longest_lasts_h=longest["lasts_h"], longest_reset_h=longest["reset_h"],
                windows=win_results, why=why)


def choose(subs, now, model="", eligible_ids=None, a=DEFAULT_AGENT_BURN, starts_by_sub=None, weight=1.0,
           allow_api_billing=False, allow_unverified_billing=False):
    """Choose the best subscription for one new start. Never refuses for lack of quota (falls back to least bad),
    and never selects a pay-per-token API key unless `allow_api_billing=True` (or unverified billing unless
    `allow_unverified_billing=True`).

    Returns None only if no subscription is eligible at all (e.g. all dead/out/short/never/paid_api).
    """
    starts_by_sub = starts_by_sub or {}
    allow = set(eligible_ids) if eligible_ids is not None else None
    evals = []
    for s in subs or ():
        sid = str(s.get("id") or "")
        if allow is not None and sid not in allow or not serves(s.get("driver"), model):
            continue
        counted_before = float(s.get("agents_at") or 0.0)
        rs = starts_by_sub.get(sid)
        if isinstance(rs, list):
            rs = recent_starts_weight(rs, now, counted_before=counted_before)
        elif rs is None:
            rs = recent_starts_weight(s.get("starts") or (), now, counted_before=counted_before)
        ev = evaluate(s, now, model=model, a=a, recent_starts=float(rs or 0.0), weight=weight,
                      allow_api_billing=allow_api_billing, allow_unverified_billing=allow_unverified_billing)
        ev["_last_unknown_start"] = float(s.get("last_unknown_start") or 0)
        evals.append(ev)

    if not evals:
        return None

    # 1. Known subscriptions that fit (non-reserve first)
    fit_normal = [e for e in evals if e["state"] == "ok" and e["fits"] and e["preference"] != "reserve"]
    if fit_normal:
        winner = max(fit_normal, key=lambda e: (round(e["score"], 9), e["min_lasts_h"], e["id"]))
        return _result(winner, evals, all_low=False)

    # 2. Unknown subscriptions (non-reserve), rate-limited to 1 start per UNKNOWN_COOLDOWN_S
    unk = [e for e in evals if e["state"] == "unknown" and e["preference"] != "reserve"
           and now - e["_last_unknown_start"] >= UNKNOWN_COOLDOWN_S]
    if unk:
        winner = min(unk, key=lambda e: (e["_last_unknown_start"], e["id"]))
        return _result(winner, evals, all_low=False, note="no fresh usage reading; trying one start")

    # 3. Reserve subscriptions that fit
    fit_reserve = [e for e in evals if e["state"] == "ok" and e["fits"] and e["preference"] == "reserve"]
    if fit_reserve:
        winner = max(fit_reserve, key=lambda e: (round(e["score"], 9), e["min_lasts_h"], e["id"]))
        return _result(winner, evals, all_low=False, note="using reserved subscription")

    # 4. Fallback: none fits -> respect preference (non-reserve before reserve) and 5h health
    #    (prefer non-reserve ok with healthy 5h -> non-reserve unknown -> non-reserve low ok -> reserve).
    alive = [e for e in evals if e["state"] in ("ok", "unknown")]
    if not alive:
        return None
    non_res = [e for e in alive if e["preference"] != "reserve"]
    tier = non_res or alive
    ok_short_healthy = [e for e in tier if e["state"] == "ok" and all(w.get("short_ok", True) for w in e.get("windows") or ())]
    unk_ready = [e for e in tier if e["state"] == "unknown" and now - e["_last_unknown_start"] >= UNKNOWN_COOLDOWN_S]
    ok_any = [e for e in tier if e["state"] == "ok"]
    if ok_short_healthy:
        winner = max(ok_short_healthy, key=lambda e: (round(e["min_lasts_h"], 9), round(e["score"], 9), e["id"]))
    elif unk_ready:
        winner = min(unk_ready, key=lambda e: (e["_last_unknown_start"], e["id"]))
    elif ok_any:
        winner = max(ok_any, key=lambda e: (round(e["min_lasts_h"], 9), round(e["score"], 9), e["id"]))
    else:
        winner = min(tier, key=lambda e: (e["_last_unknown_start"], e["id"]))
    return _result(winner, evals, all_low=True, note="all subscriptions are low; picked the one that lasts longest")


def _result(winner, evals, all_low=False, note=""):
    clean_evals = [{k: v for k, v in e.items() if not k.startswith("_")} for e in evals]
    others = [e for e in clean_evals if e["id"] != winner["id"]]
    skipped = [e for e in others if not e["fits"] and e["state"] == "ok"]
    why = note or winner["why"]
    if not note and skipped:
        worst = min(skipped, key=lambda e: e["min_lasts_h"])
        why = f"{winner['label']} ({worst['label']} would last only {fmt_hours(worst['min_lasts_h'])})"
    return {"id": winner["id"], "label": winner["label"], "fits": winner["fits"], "all_low": all_low,
            "score": round(winner["score"], 4), "lasts_h": round(winner["min_lasts_h"], 2),
            "why": why, "evaluated": clean_evals}


# ---------- plain-English formatting ----------

def fmt_hours(hours):
    h = max(0.0, float(hours or 0.0))
    if h < 1.0:
        return f"{max(1, int(round(h * 60)))} min"
    if h < 48.0:
        return f"{h:.1f} h" if h < 10.0 else f"{int(round(h))} h"
    return f"{int(round(h / 24.0))} days"


def explain_sub(ev, now):
    """One plain-English status line for `box router` and the dashboard."""
    st = ev.get("state")
    if st == "dead":
        return f"{ev['label']}: unavailable ({ev.get('refusal_reason') or 'sign in again'})"
    if st == "out":
        until = int(ev.get("until") or 0)
        back = f", back in {fmt_hours((until - now) / 3600.0)}" if until > now else ""
        return f"{ev['label']}: used up{back}"
    if st == "short":
        until = int(ev.get("until") or 0)
        back = f", retry in {fmt_hours((until - now) / 3600.0)}" if until > now else ""
        return f"{ev['label']}: refusing requests{back}"
    if st == "never":
        return f"{ev['label']}: excluded"
    if st == "paid_api":
        return f"{ev['label']}: pay-per-token API key (skipped automatically)"
    if st == "unverified_billing":
        return f"{ev['label']}: billing mode unverified (skipped)"
    if st == "unknown":
        return f"{ev['label']}: usage unknown"
    ag = ev.get("agents") or 0
    ag_txt = f"{ag} agent{'s' if ag != 1 else ''}" if ag else "idle"
    rst = f", resets in {fmt_hours(ev['longest_reset_h'])}" if ev.get("longest_reset_h") else ""
    pref = f" [{ev['preference']}]" if ev.get("preference") not in (None, "normal") else ""
    proxy = " [proxy]" if ev.get("billing") == "proxy" else ""
    return f"{ev['label']}: lasts about {fmt_hours(ev['min_lasts_h'])}{rst} ({ag_txt}){pref}{proxy}"
