#!/usr/bin/env python3
"""
MDM profile / CA renewal diagnostics, shared by:
  - report-macos-blueprint-status.sh   (per-Mac Likely Cause + expiry columns)
  - report-jamfpro-configuration.py    (macOS Health Check + fleet summary)

Read-only. Pure logic only: the callers fetch the data with jamf-cli and hand
the parsed JSON in, so there is one set of rules and no jamf-cli calls here.

Data sources (all verified against a live tenant):
  inventory   jamf-cli pro computer-inventory list --section GENERAL
                general.mdmProfileExpiration, general.lastContact,
                general.lastCheckIn, general.managementId
  settings    jamf-cli pro device-communication-settings get
                mdmProfileComputerExpirationLimitInDays,
                autoRenewComputerMdmProfileWhenCaRenewed,
                autoRenewComputerMdmProfileWhenDeviceIdentityCertExpiring
  ca          jamf-cli pro certificate-authority active
                notAfter (epoch seconds)
  commands    jamf-cli pro mdm list --filter
                "command==INSTALL_PROFILE;profileId==-20;dateSent=ge=<ISO>"
                A Renew MDM Profile command is an INSTALL_PROFILE with
                profileId -20 (there is no dedicated command type).
                commandState is PENDING / ACKNOWLEDGED / ERROR / NOT_NOW.

  notifications  jamf-cli pro jamf-pro-notifications list
                Jamf Pro's own banner alerts, tenant-wide. The APNs / CA ones
                (PUSH_CERT_*, APNS_*, BUILT_IN_CA_*) give APNs and CA health
                without looking at any one Mac. An empty list means healthy.
  pending       jamf-cli pro mdm list --filter
                "clientManagementId=in=(a,b,...);status==Pending;command==INSTALL_PROFILE"
                A Mac checking in with a large backlog of pending profile
                installs (default 20+) has a broken MDM channel or APNs issue.

  per-Mac detail (only for Macs that look stuck, capped per run):
    jamf-cli pro mdm-renewal-device-common-details get <managementId>
                Jamf's own renewal flags for the Mac
                (mdmProfileNeedsRenewalDueToCaRenewed / ...DueToDeviceIdentityCertExpiring,
                renewMdmProfileStartDate) and the check-in / server URL baked
                into the Mac's MDM profile.
    jamf-cli pro mdm-renewal get <managementId>
                Recorded renewal errors (SERVER_ERROR / CHECK_IN_ERROR / OTHER)
                with the renewal strategies tried. 404 = no errors recorded.
    jamf-cli pro jamf-pro-server-url get
                The tenant's MDM server URL, to spot a profile pointing elsewhere.

Per-Mac APNs topic checks are intentionally not included (no Jamf Pro API).
"""

from datetime import datetime, timedelta, timezone

DEFAULT_WINDOW_DAYS = 180   # used only when the tenant setting is unreadable
DEFAULT_STALE_DAYS = 14     # no contact for longer than this = not checking in
DEFAULT_COMM_DAYS = 3       # renew command pending/failed this long = comm problem
DEFAULT_LOOKBACK_DAYS = 90  # how far back to look for renew commands
DEFAULT_DETAIL_MAX = 50     # per-Mac detail lookups allowed per run
DEFAULT_PENDING_THRESHOLD = 20  # pending profile installs that signal MDM/APNs trouble
PENDING_BATCH = 50          # management IDs per scoped pending-profiles query
PENDING_BULK_OVER = 200     # above this many Macs, one fleet-wide query is cheaper

# Jamf Pro notification types that mean the APNs push channel or the built-in CA
# is unhealthy. Anything else in the list (licence counts, VPP, ...) is ignored.
APNS_ALERT_TYPES = {"APNS_CERT_REVOKED", "APNS_CONNECTION_FAILURE", "PUSH_CERT_EXPIRED",
                    "PUSH_CERT_WILL_EXPIRE", "PUSH_PROXY_CERT_EXPIRED"}
CA_ALERT_TYPES = {"BUILT_IN_CA_EXPIRED", "BUILT_IN_CA_EXPIRING", "BUILT_IN_CA_RENEWAL_FAILED",
                  "MDM_EXTERNAL_SIGNING_CERTIFICATE_EXPIRED",
                  "MDM_EXTERNAL_SIGNING_CERTIFICATE_EXPIRING"}
CA_MATCH_TOLERANCE = timedelta(hours=1)

# pattern codes
NOT_DUE = "not-due"
UNKNOWN = "unknown"
EXPIRED = "expired"
OFFLINE = "offline"
CA_LIMITING = "ca-limiting"
COMM_PROBLEM = "comm-problem"
NOT_TRIGGERED = "not-triggered"
IN_PROGRESS = "in-progress"

PATTERN_LABELS = {
    NOT_DUE: "Not yet due",
    UNKNOWN: "Unknown",
    EXPIRED: "Profile expired",
    OFFLINE: "Inside window, not checking in",
    CA_LIMITING: "Limited by built-in CA expiry",
    COMM_PROBLEM: "Renew command stuck",
    NOT_TRIGGERED: "Inside window, renewal not triggered",
    IN_PROGRESS: "Inside window, renewal in progress",
}

# (cause, advice) per pattern. Written so they can be dropped straight into a
# spreadsheet cell.
PATTERN_TEXT = {
    EXPIRED: ("MDM profile already expired - cannot self-renew",
              "Remove the expired profile if possible and run "
              "'sudo profiles renew -type enrollment'; otherwise re-enrol"),
    OFFLINE: ("Inside renewal window but Mac is not checking in",
              "Not an MDM profile fault yet - chase the device or check connectivity"),
    CA_LIMITING: ("Profile expiry matches the built-in CA expiry - the CA is the limiting factor",
                  "Renew the built-in CA (this also triggers profile renewal)"),
    COMM_PROBLEM: ("Renew MDM Profile command pending or failed - MDM communication problem",
                   "Check APNs certificate and Management History; try a manual "
                   "Renew MDM Profile"),
    NOT_TRIGGERED: ("Inside renewal window, checking in, but no Renew MDM Profile command seen",
                    "Check MDM profile settings (Settings > Global > MDM profile settings); "
                    "send Renew MDM Profile"),
    IN_PROGRESS: ("Inside renewal window, renewal command sent recently",
                  "No action yet - renewal completes after the next MDM check-in"),
}


def host_of(url):
    """Lowercase host of a URL, '' if there is none."""
    u = str(url or "").strip().lower()
    if not u:
        return ""
    u = u.split("://", 1)[-1]
    return u.split("/", 1)[0].split(":", 1)[0]


def parse_dt(value):
    """Parse an ISO string, epoch seconds or epoch millis. None if unusable."""
    if value in (None, "", 0):
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = value / 1000.0 if value > 1e11 else float(value)
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    if s.isdigit():
        return parse_dt(int(s))
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.year <= 1971:  # Jamf uses 1970-01-01 for "never"
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def last_contact_value(general):
    """Last contact/check-in from an inventory GENERAL block.

    Jamf's current schema uses lastContact / lastCheckIn; older responses used
    lastContactTime. The newest of whatever is present wins.
    """
    best = None
    for key in ("lastContact", "lastCheckIn", "lastContactTime"):
        dt = parse_dt((general or {}).get(key))
        if dt and (best is None or dt > best):
            best = dt
    return best


class RenewalContext:
    """Per-run shared data: settings, CA expiry and renew commands."""

    def __init__(self, settings=None, ca=None, commands=None,
                 window_days=None, stale_days=DEFAULT_STALE_DAYS,
                 comm_days=DEFAULT_COMM_DAYS, now=None,
                 notifications=None, pending_profiles=None,
                 pending_threshold=DEFAULT_PENDING_THRESHOLD, server_url=None):
        self.now = now or datetime.now(timezone.utc)
        self.stale_days = stale_days
        self.comm_days = comm_days
        self.notes = []   # limitations to show the operator once per run

        settings = settings if isinstance(settings, dict) and not settings.get("error") else {}
        self.settings_known = bool(settings)
        cfg_window = settings.get("mdmProfileComputerExpirationLimitInDays")
        if window_days is not None:
            self.window_days = int(window_days)
        elif isinstance(cfg_window, int) and cfg_window > 0:
            self.window_days = cfg_window
        else:
            self.window_days = DEFAULT_WINDOW_DAYS
            self.notes.append(
                f"Renewal window setting unreadable; assuming {DEFAULT_WINDOW_DAYS} days")
        self.auto_renew_ca = settings.get("autoRenewComputerMdmProfileWhenCaRenewed")
        self.auto_renew_cert = settings.get(
            "autoRenewComputerMdmProfileWhenDeviceIdentityCertExpiring")

        ca = ca if isinstance(ca, dict) and not ca.get("error") else {}
        self.ca_not_after = parse_dt(ca.get("notAfter"))
        if self.ca_not_after is None:
            self.notes.append("Built-in CA expiry unreadable; CA pattern not checked")

        server_url = server_url.get("url") if isinstance(server_url, dict) else server_url
        self.server_host = host_of(server_url)

        # tenant-wide APNs / CA health from Jamf Pro's own alerts
        self.pending_threshold = pending_threshold
        self.notifications_known = isinstance(notifications, list)
        types = {str(n.get("type") or "") for n in (notifications or []) if isinstance(n, dict)}
        self.apns_alerts = sorted(types & APNS_ALERT_TYPES)
        self.ca_alerts = sorted(types & CA_ALERT_TYPES)
        if not self.notifications_known:
            self.notes.append(
                "Jamf Pro notifications unavailable; APNs / CA alerts not checked")

        # pending INSTALL_PROFILE commands per managementId
        self.pending_by_mgmt = {}
        self.pending_known = isinstance(pending_profiles, list)
        if not self.pending_known:
            self.notes.append(
                "Pending profile installs unavailable; backlog check skipped")
        for c in (pending_profiles or []):
            m = ((c.get("client") or {}).get("managementId") or "").lower()
            if m:
                self.pending_by_mgmt[m] = self.pending_by_mgmt.get(m, 0) + 1

        # latest renew command per managementId
        self.renew_by_mgmt = {}
        cmds = commands if isinstance(commands, list) else []
        self.commands_known = isinstance(commands, list)
        if not self.commands_known:
            self.notes.append(
                "Renew command history unavailable; stuck/untriggered renewals "
                "cannot be told apart")
        for c in cmds:
            mgmt = ((c.get("client") or {}).get("managementId") or "").lower()
            sent = parse_dt(c.get("dateSent"))
            if not mgmt or sent is None:
                continue
            prev = self.renew_by_mgmt.get(mgmt)
            if prev is None or sent > prev["sent"]:
                err = c.get("commandError") if isinstance(c.get("commandError"), dict) else {}
                self.renew_by_mgmt[mgmt] = {
                    "sent": sent,
                    "state": str(c.get("commandState") or "").upper(),
                    "error": str(err.get("errorEnglishDescription")
                                 or err.get("errorLocalizedDescription")
                                 or err.get("errorDomain") or "").strip(),
                    "error_code": err.get("errorCode"),
                }

    @property
    def ca_days_left(self):
        if self.ca_not_after is None:
            return None
        return (self.ca_not_after - self.now).total_seconds() / 86400.0

    @property
    def ca_inside_window(self):
        d = self.ca_days_left
        return d is not None and d <= self.window_days


def _apns_prefix(ctx):
    if ctx.apns_alerts:
        return ("Jamf Pro is reporting APNs alert(s) (" + ", ".join(ctx.apns_alerts)
                + "): fix that first. ")
    return ""


def classify(ctx, expiry, last_contact, mgmt_id, managed=None, mdm_capable=None):
    """Classify one Mac. Returns a dict:

    pattern, label, cause, advice, days_to_expiry (int|None),
    days_since_contact (int|None), expiry (datetime|None), unknown_reason,
    pending_profiles (int|None).
    Pass already-parsed datetimes (use parse_dt / last_contact_value).
    managed / mdm_capable are optional booleans from the inventory (None =
    not known) and only sharpen the "renewal not triggered" advice.
    """
    now = ctx.now
    mgmt_key = (mgmt_id or "").lower()
    pending = ctx.pending_by_mgmt.get(mgmt_key, 0) if ctx.pending_known else None
    out = {"pattern": UNKNOWN, "label": PATTERN_LABELS[UNKNOWN], "cause": "",
           "advice": "", "days_to_expiry": None, "days_since_contact": None,
           "expiry": expiry, "unknown_reason": "", "pending_profiles": pending}

    contact_days = None
    if last_contact is not None:
        contact_days = (now - last_contact).total_seconds() / 86400.0
        out["days_since_contact"] = int(contact_days // 1)
    recent = contact_days is not None and contact_days <= ctx.stale_days

    def done(pattern, cause=None, advice=None):
        out["pattern"] = pattern
        out["label"] = PATTERN_LABELS[pattern]
        base_cause, base_advice = PATTERN_TEXT.get(pattern, ("", ""))
        out["cause"] = cause if cause is not None else base_cause
        out["advice"] = advice if advice is not None else base_advice
        return out

    if expiry is None:
        out["unknown_reason"] = "no MDM profile expiration in inventory"
        out["cause"] = "Unknown - " + out["unknown_reason"]
        return out
    days = (expiry - now).total_seconds() / 86400.0
    out["days_to_expiry"] = int(days // 1)

    if days < 0:
        # a Mac that still checks in can usually renew from the command line;
        # one that has been away needs to come online first
        if recent:
            return done(
                EXPIRED,
                "MDM profile already expired but the Mac is still checking in",
                "Run 'sudo profiles renew -type enrollment' on the Mac; if that "
                "fails, remove the expired profile and re-enrol")
        away = ("no contact recorded" if contact_days is None
                else f"no contact for ~{int(contact_days)}d")
        return done(
            EXPIRED,
            f"MDM profile already expired and the Mac is not checking in ({away})",
            "Bring the Mac online first - an expired profile cannot self-renew. "
            "Once it is online run 'sudo profiles renew -type enrollment'; if "
            "that fails, re-enrol")

    # A big backlog of pending profile installs on a Mac that IS checking in
    # means the MDM channel or APNs is broken, whatever the expiry says. An
    # offline Mac is excluded: it simply has not collected its commands.
    if (pending is not None and pending >= ctx.pending_threshold and recent):
        return done(
            COMM_PROBLEM,
            f"{pending} profile install(s) pending while the Mac is checking in - "
            "MDM channel or APNs problem",
            _apns_prefix(ctx) + "Check Management History for the Mac and the "
            "APNs certificate; try Renew MDM Profile, then a Blank Push")

    if days > ctx.window_days:
        return done(NOT_DUE)

    # inside the renewal window from here on
    if last_contact is None:
        out["unknown_reason"] = "never contacted / no last contact recorded"
        return done(OFFLINE, "Inside renewal window and no contact recorded")
    if not recent:
        return done(OFFLINE, f"Inside renewal window, no contact for "
                             f"~{int(contact_days)}d (not checking in)")

    if ctx.ca_not_after is not None and abs(expiry - ctx.ca_not_after) <= CA_MATCH_TOLERANCE:
        return done(CA_LIMITING)

    cmd = ctx.renew_by_mgmt.get(mgmt_key)
    if cmd is None:
        if not ctx.commands_known:
            out["unknown_reason"] = "renew command history unavailable"
            out["cause"] = ("Inside renewal window - command history unavailable, "
                            "cannot tell why it has not renewed")
            return out
        return done(NOT_TRIGGERED, *_not_triggered_text(ctx, managed, mdm_capable))
    age_days = (now - cmd["sent"]).total_seconds() / 86400.0
    if cmd["state"] in ("PENDING", "ERROR", "NOT_NOW", "COMMAND_FORMAT_ERROR"):
        if age_days >= ctx.comm_days:
            why = f" (error: {cmd['error']})" if cmd.get("error") else ""
            return done(
                COMM_PROBLEM,
                f"Renew MDM Profile command {cmd['state'].lower()} for "
                f"~{int(age_days)}d{why} - MDM communication problem",
                _apns_prefix(ctx) + PATTERN_TEXT[COMM_PROBLEM][1])
        return done(IN_PROGRESS)
    # acknowledged but expiry still inside the window
    if age_days <= ctx.stale_days:
        return done(IN_PROGRESS)
    return done(NOT_TRIGGERED, *_not_triggered_text(ctx, managed, mdm_capable))


def _not_triggered_text(ctx, managed, mdm_capable):
    """Cause and advice for a Mac that is inside the window but never renewed.

    Names the likeliest reason from what we know instead of a generic hint.
    """
    if managed is False:
        return ("Inside renewal window but the Mac is not managed - the MDM "
                "channel is inactive so it cannot renew",
                "Re-enrol the Mac (ADE or user-initiated) so it has a working MDM profile")
    if mdm_capable is False:
        return ("Inside renewal window but the Mac is not MDM-capable - it "
                "cannot receive the renewal command",
                "Check enrolment and user-approved MDM; re-enrol via ADE if needed")
    if ctx.auto_renew_cert is False:
        return ("Inside renewal window and auto-renew is OFF in the tenant's MDM "
                "profile settings",
                "Turn on automatic renewal (Settings > Global > MDM profile "
                "settings); the Mac renews at its next check-in")
    return (PATTERN_TEXT[NOT_TRIGGERED][0],
            "Settings look correct, so confirm in Management History that the "
            "Mac takes MDM commands (last contact may be a jamf binary "
            "check-in, not MDM); send Renew MDM Profile")


def fleet_summary(ctx, results):
    """Fleet-level counts and a conclusion from a list of classify() dicts."""
    counts = {p: 0 for p in PATTERN_LABELS}
    for r in results:
        counts[r["pattern"]] += 1
    total = len(results)
    inside = sum(counts[p] for p in (OFFLINE, CA_LIMITING, COMM_PROBLEM,
                                      NOT_TRIGGERED, IN_PROGRESS))
    backlog = sum(1 for r in results
                  if r.get("pending_profiles") is not None
                  and r["pending_profiles"] >= ctx.pending_threshold)

    flags = []
    if ctx.apns_alerts:
        flags.append("Jamf Pro APNs alert(s): " + ", ".join(ctx.apns_alerts))
    if ctx.ca_alerts:
        flags.append("Jamf Pro CA alert(s): " + ", ".join(ctx.ca_alerts))
    if ctx.auto_renew_cert is False:
        flags.append("auto-renew when the identity certificate is expiring is OFF")
    if ctx.ca_not_after is not None and ctx.ca_inside_window:
        flags.append(f"built-in CA expires in {int(ctx.ca_days_left)}d, inside the window")
    if ctx.auto_renew_ca is False and ctx.ca_inside_window:
        flags.append("auto-renew on CA renewal is OFF")

    if ctx.apns_alerts:
        conclusion = ("APNs problem: Jamf Pro reports " + ", ".join(ctx.apns_alerts)
                      + ". Fix the APNs certificate before touching individual Macs")
        status = "Warning"
    elif total == 0 or (inside == 0 and backlog == 0 and not counts[EXPIRED]):
        conclusion = "No Macs inside the renewal window"
        status = "OK"
    else:
        share = inside / total if total else 0
        fleetwide = inside >= 5 and share >= 0.5
        if ctx.ca_inside_window or counts[CA_LIMITING] >= max(3, inside // 2):
            conclusion = "CA problem: renew the built-in CA before touching individual Macs"
            status = "Warning"
        elif ctx.auto_renew_cert is False and inside:
            conclusion = ("Settings problem: auto-renew is OFF in MDM profile settings")
            status = "Warning"
        elif fleetwide and counts[NOT_TRIGGERED] >= inside // 2:
            conclusion = ("Fleet-wide: most Macs are inside the window and none renewed. "
                          "Check the renewal setting, the CA and APNs first")
            status = "Warning"
        elif counts[COMM_PROBLEM] >= max(3, max(inside, backlog) // 3):
            conclusion = ("Likely APNs / MDM communication problem (many Macs with "
                          "stuck renewals or large pending profile backlogs)")
            status = "Warning"
        else:
            conclusion = "Individual devices only: no fleet-wide pattern"
            status = "Info"
        if counts[EXPIRED]:
            status = "Warning"
    return {"total": total, "inside_window": inside, "backlog": backlog,
            "counts": counts, "flags": flags, "conclusion": conclusion,
            "status": status}


# Patterns worth a per-Mac detail lookup (two extra calls each).
DETAIL_PATTERNS = (NOT_TRIGGERED, COMM_PROBLEM)

_ERROR_ADVICE = {
    "CHECK_IN_ERROR": ("the Mac could not complete the check-in for the renewal",
                       "Confirm the Mac can reach the Jamf Pro MDM check-in URL "
                       "(network, proxy, certificate trust), then retry Renew MDM Profile"),
    "SERVER_ERROR": ("Jamf Pro hit a server error building the renewal",
                     "Retry Renew MDM Profile; if it keeps failing check the Jamf "
                     "Pro logs or contact support"),
    "OTHER": ("an unclassified renewal error was recorded",
              "Check Management History for the Mac and retry Renew MDM Profile"),
}


def refine(ctx, verdict, common=None, errors=None):
    """Sharpen a stuck-Mac verdict with Jamf's own per-Mac renewal data.

    common: parsed `mdm-renewal-device-common-details get` (dict) or None
    errors: parsed `mdm-renewal get` (list) or None. A 404 / failure should
            be passed as None (or []): nothing recorded.
    Returns the same verdict dict with 'detail' set to the evidence used.
    """
    detail = []
    common = common if isinstance(common, dict) and not common.get("error") else None
    errors = errors if isinstance(errors, list) else []

    # 1. profile points at a different MDM server than the tenant uses
    if common and ctx.server_host:
        host = host_of(common.get("mdmServerUrl") or common.get("mdmCheckinUrl"))
        if host and host != ctx.server_host:
            verdict["pattern"] = COMM_PROBLEM
            verdict["label"] = PATTERN_LABELS[COMM_PROBLEM]
            verdict["cause"] = (f"The Mac's MDM profile points at {host}, not this "
                                f"tenant ({ctx.server_host}) - renewal cannot complete")
            verdict["advice"] = "Re-enrol the Mac so it gets a profile for the right server"
            verdict["detail"] = ["server URL mismatch"]
            return verdict

    # 2. errors Jamf recorded while trying to renew
    if errors:
        types = {}
        last = None
        strategies = set()
        for item in errors:
            err = (item or {}).get("error") or {}
            t = str(err.get("mdmRenewalErrorType") or "OTHER")
            types[t] = types.get(t, 0) + (err.get("failureCount") or 1)
            ts = parse_dt(err.get("errorTimeStamp"))
            if ts and (last is None or ts > last):
                last = ts
            for st in (item or {}).get("strategies") or []:
                if st.get("mdmRenewalStrategyType"):
                    strategies.add(str(st["mdmRenewalStrategyType"]))
        main = max(types, key=types.get)
        what, how = _ERROR_ADVICE.get(main, _ERROR_ADVICE["OTHER"])
        counts = ", ".join(f"{k} x{v}" for k, v in sorted(types.items()))
        when = f", last {last.strftime('%Y-%m-%d')}" if last else ""
        tried = f"; strategies tried: {', '.join(sorted(strategies))}" if strategies else ""
        verdict["pattern"] = COMM_PROBLEM
        verdict["label"] = PATTERN_LABELS[COMM_PROBLEM]
        verdict["cause"] = f"Jamf recorded renewal errors ({counts}{when}): {what}{tried}"
        verdict["advice"] = _apns_prefix(ctx) + how
        verdict["detail"] = [f"renewal errors: {counts}"]
        return verdict

    # 3. Jamf's own "needs renewal" flags decide between the two NOT_TRIGGERED cases
    if (common and verdict["pattern"] == NOT_TRIGGERED
            and verdict["cause"] == PATTERN_TEXT[NOT_TRIGGERED][0]):
        flagged = bool(common.get("mdmProfileNeedsRenewalDueToCaRenewed")
                       or common.get("mdmProfileNeedsRenewalDueToDeviceIdentityCertExpiring"))
        started = common.get("renewMdmProfileStartDate")
        if flagged:
            verdict["cause"] = ("Jamf has flagged this Mac for renewal and is waiting "
                                "for it to take an MDM command")
            verdict["advice"] = (_apns_prefix(ctx) + "Send a Blank Push or Renew MDM "
                                 "Profile and check Management History that the Mac "
                                 "acknowledges commands")
            detail.append("flagged for renewal")
        else:
            verdict["cause"] = ("Inside the renewal window but Jamf has not flagged "
                                "this Mac for renewal")
            verdict["advice"] = ("Check the MDM profile renewal setting (Settings > "
                                 "Global > MDM profile settings) and send Renew MDM "
                                 "Profile to start it manually")
            detail.append("not flagged for renewal")
        if started:
            detail.append(f"renewal started {started}")
    verdict["detail"] = detail
    return verdict
