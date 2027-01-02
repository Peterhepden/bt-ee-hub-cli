"""`hubctl audit`: compare the hub with the policy file and say what's wrong.

Every check is a read. A check whose policy key is missing is skipped. The
result is a list of :class:`Finding` (``ok``, ``warn`` or ``fail``); the CLI
exits 1 if anything failed, so it can run from a scheduled task.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from hubctl import model
from hubctl import policy as policy_mod
from hubctl.errors import PolicyError
from hubctl.known import norm_mac
from hubctl.policy import Forward, Policy, Reservation

Status = Literal["ok", "warn", "fail"]


@dataclass(frozen=True)
class Finding:
    check: str
    status: Status
    text: str


def _forward_matches(rule: model.PortMapping, allowed: Forward) -> bool:
    if (rule.protocol or "").upper() != allowed.proto or rule.external_port != allowed.port:
        return False
    if rule.internal_client != allowed.to:
        return False
    end = rule.external_port_end or rule.external_port
    if allowed.port_end and end != allowed.port_end:
        return False
    if not allowed.port_end and end not in (rule.external_port, 0):
        return False
    # Left out of the policy, the device's own port must be the same as the outside one:
    # an allowed web port must not turn out to lead to the device's SSH.
    inside = rule.internal_port or rule.external_port
    return inside == (allowed.internal_port or allowed.port)


def _rule_text(r: model.PortMapping) -> str:
    end = f"-{r.external_port_end}" if r.external_port_end and r.external_port_end != r.external_port else ""
    return (
        f"#{r.index} {r.name or '-'}: {r.protocol} {r.external_port}{end} -> "
        f"{r.internal_client}:{r.internal_port} ({r.origin or '?'})"
    )


def check_forwards(policy: Policy, rules: list[model.PortMapping]) -> list[Finding]:
    out: list[Finding] = []
    live = [r for r in rules if r.enabled is not False]  # unknown counts as on
    for r in live:
        if r.internal_client in policy.deny_hosts:
            out.append(Finding("forwards", "fail", f"forward to a deny_hosts device: {_rule_text(r)}"))
    if policy.forwards is None:
        if policy.deny_hosts and not out:
            out.append(Finding("forwards", "ok", "no forward to a deny_hosts device"))
        return out
    for r in live:
        if not any(_forward_matches(r, f) for f in policy.forwards):
            out.append(Finding("forwards", "fail", f"forward not in the policy: {_rule_text(r)}"))
    for f in policy.forwards:
        if not any(_forward_matches(r, f) for r in live):
            out.append(Finding("forwards", "warn", f"expected forward missing or off: {f.describe()}"))
    if not any(f.check == "forwards" for f in out):
        out.append(Finding("forwards", "ok", f"{len(live)} enabled forward(s), all in the policy"))
    return out


def check_pinholes(policy: Policy, holes: list[model.Pinhole], now: str) -> list[Finding]:
    if policy.pinholes is None or policy.pinholes:
        return []
    out: list[Finding] = []
    for p in holes:
        if p.enabled is False:
            continue
        text = f"{p.kind} {p.protocol} {p.ports} -> {p.dest_ip} ({p.description or '-'})"
        if p.expired(now):
            out.append(
                Finding(
                    "pinholes",
                    "warn",
                    f"stale pinhole still listed (lease ended {p.expires}): {text}. "
                    "It can still let traffic in until the hub restarts",
                )
            )
        else:
            out.append(Finding("pinholes", "fail", f"open pinhole a LAN device made itself: {text}"))
    if not out:
        out.append(Finding("pinholes", "ok", "no NAT-PMP/PCP pinholes"))
    return out


def check_firewall(policy: Policy, rules: list[model.FirewallRule]) -> list[Finding]:
    """Rules someone added to the hub's firewall. The hub's own aren't judged, only counted."""
    if policy.firewall_rules is not False:
        return []
    if not rules:
        return [Finding("firewall_rules", "warn", "the hub isn't listing its firewall rules; check skipped")]
    extra = [r for r in rules if r.creator not in model.FIREWALL_CREATORS and r.enabled is not False]
    if not extra:
        own = sum(r.creator == "Defaults" for r in rules)
        return [Finding("firewall_rules", "ok", f"only the hub's own {own} firewall rule(s)")]
    return [
        Finding(
            "firewall_rules",
            "fail",
            f"firewall rule made by {r.creator or 'an unknown creator'}: {r.target} {r.protocol} "
            f"{r.source} -> {r.dest} port {r.ports} ({r.description or '-'})",
        )
        for r in extra
    ]


def check_reservations(expected: list[Reservation], pool: model.DhcpPool) -> list[Finding]:
    out: list[Finding] = []
    have = {norm_mac(r.mac or "") or (r.mac or ""): r for r in pool.reservations}  # the policy's spelling
    for want in expected:
        got = have.get(want.mac)
        label = f"{want.name or want.mac} -> {want.ip}"
        if got is None:
            out.append(Finding("reservations", "fail", f"reservation missing: {label}"))
        elif got.ip != want.ip:
            out.append(Finding("reservations", "fail", f"reservation changed: {label} (now {got.ip})"))
        elif got.enabled is False:
            out.append(Finding("reservations", "fail", f"reservation switched off: {label}"))
    wanted = {w.mac for w in expected}
    for r in pool.reservations:
        if (norm_mac(r.mac or "") or r.mac) not in wanted:
            out.append(Finding("reservations", "warn", f"reservation not in the policy: {r.mac} -> {r.ip}"))
    if not out:
        out.append(Finding("reservations", "ok", f"{len(expected)} reservation(s) as expected"))
    return out


def _wifi(hub: model.InstanceGetter, policy: Policy) -> list[Finding]:
    out: list[Finding] = []
    radios = model.radios_enabled(hub)
    if policy.wifi_radios is not None:
        wrong = [r for r, on in radios.items() if on is not policy.wifi_radios]
        want = "on" if policy.wifi_radios else "off"
        if not radios:
            text = "the hub isn't listing its Wi-Fi radios just now; check skipped"
            out.append(Finding("wifi_radios", "warn", text))
        elif wrong:
            out.append(Finding("wifi_radios", "fail", f"should be {want}: {', '.join(wrong)}"))
        else:
            out.append(Finding("wifi_radios", "ok", f"all {len(radios)} radio(s) {want}"))
    if policy.wps is None and policy.open_wifi is None:
        return out
    ssids = model.ssid_switches(hub)
    aps = model.access_point_security(hub)
    if not aps or not ssids:
        what = "access points" if not aps else "Wi-Fi networks"
        text = f"the hub isn't listing its {what} just now; WPS/open checks skipped"
        out.append(Finding("wifi", "warn", text))
        return out

    def broadcasting(ap: model.AccessPointSecurity) -> bool:
        """Off only if one of the three switches is known to be off: unknown counts as on."""
        ssid = ssids.get(ap.ssid_ref or "", {})
        radio = (ssid.get("LowerLayers") or "").rstrip(".")
        off = ssid.get("Enable", "").lower() in ("0", "false")
        return model.is_broadcasting(False if off else None, ap.enabled, radios.get(radio)) is not False

    def name(ap: model.AccessPointSecurity) -> str:
        return (
            f"AccessPoint.{ap.index} ({ssids.get(ap.ssid_ref or '', {}).get('SSID') or ap.ssid_ref or '?'})"
        )

    live = [ap for ap in aps if broadcasting(ap)]
    if policy.open_wifi is False:
        bad = [(ap, why) for ap in live if (why := _open(ap.mode))]
        out += [Finding("open_wifi", "fail", f"{why}: {name(ap)}") for ap, why in bad]
        if not bad:
            out.append(Finding("open_wifi", "ok", f"no open network broadcasting ({len(live)} broadcasting)"))
    if policy.wps is False:
        bad_wps = [ap for ap in live if ap.wps is not False]  # unknown counts as on
        out += [
            Finding(
                "wps",
                "fail",
                f"WPS is {'on' if ap.wps else 'not known to be off'} for a broadcasting network: {name(ap)}",
            )
            for ap in bad_wps
        ]
        idle = [ap for ap in aps if ap.wps and ap not in live]
        if not bad_wps:
            note = f" (on for {len(idle)} network(s) that are off)" if idle else ""
            out.append(Finding("wps", "ok", f"no broadcasting network has WPS on{note}"))
    return out


def _open(mode: str | None) -> str | None:
    """Why a network with this security mode counts as open, or None if joining takes a password.

    Only the WPA modes (personal or enterprise) pass. Anything hubctl doesn't know fails:
    Enhanced Open (OWE), for one, encrypts but lets anyone join.
    """
    text = (mode or "None").strip()
    if text.lower() == "none":
        return "open network (no password) is broadcasting"
    if text.lower().startswith("wep"):
        return f"{text} is as good as open (cracked in minutes)"
    if not text.lower().startswith("wpa"):
        return f"security mode {text} is not one known to need a password"
    return None


def run(hub: model.InstanceGetter, policy: Policy) -> list[Finding]:
    """Every check the policy asks for, against the hub as it is now."""
    out: list[Finding] = []
    if policy.upnp is not None:
        now = model.upnp_enabled(hub)
        want = "on" if policy.upnp else "off"
        status: Status = "ok" if now is policy.upnp else "fail"
        out.append(
            Finding(
                "upnp",
                status,
                f"UPnP is {'on' if now else 'off' if now is False else 'unknown'} (policy: {want})",
            )
        )
    rules = model.port_mappings(hub)
    out += check_forwards(policy, rules)
    if policy.pinholes is False:
        chains = model.pinhole_chains(hub)
        if chains:
            now_text = model.hub_time(hub) or datetime.now(UTC).isoformat()
            out += check_pinholes(policy, model.pinholes(hub, chains), now_text)
        else:  # the hub keeps that chain when it is empty: not listed is not the same as clear
            text = "the hub isn't listing the firewall chain pinholes are kept in; check skipped"
            out.append(Finding("pinholes", "warn", text))
    if policy.firewall_rules is False:
        out += check_firewall(policy, model.firewall_rules(hub))
    out += _wifi(hub, policy)
    if policy.dns_servers is not None or policy.reservations is not None:
        pool = model.dhcp_pool(hub)
        if policy.dns_servers is not None:
            want_dns = re.split(r"[,\s]+", policy.dns_servers.strip())
            have_dns = re.split(r"[,\s]+", (pool.dns_servers or "").strip())
            if want_dns == have_dns:
                out.append(Finding("dns_servers", "ok", f"DHCP hands out DNS {pool.dns_servers}"))
            else:
                out.append(
                    Finding(
                        "dns_servers",
                        "fail",
                        f"DHCP hands out DNS {pool.dns_servers or '(none)'}, "
                        f"policy says {policy.dns_servers}",
                    )
                )
        if policy.reservations is not None:
            out += check_reservations(policy.reservations, pool)
    return out


def _unreadable(kind: str, row: dict[str, Any]) -> str | None:
    """Why the policy file would refuse this row, or None if it reads back fine."""
    try:
        policy_mod.parse({kind: [row]})
    except PolicyError as exc:
        return str(exc).removeprefix(f"{kind} #1: ")
    return None


def policy_from_hub(hub: model.InstanceGetter) -> Policy:
    """A policy that matches the hub as it is now: a starting point for `audit --init`.

    What can't go in (a check the hub gave no answer for, a row the policy file has no
    way to write) is listed in :attr:`Policy.notes` and left out: the audit then
    reports such a forward as not in the policy, which is the safe way round.
    """
    notes: list[str] = []
    radio_states = model.radios_enabled(hub)
    radios = set(radio_states.values())
    pool = model.dhcp_pool(hub)
    names = {(h.mac_address or "").lower(): h.label for h in model.hosts(hub)}
    extra = [
        r
        for r in model.firewall_rules(hub)
        if r.creator not in model.FIREWALL_CREATORS and r.enabled is not False
    ]
    forwards: list[Forward] = []
    for r in model.port_mappings(hub):
        if r.enabled is False:
            continue
        row: dict[str, Any] = {
            "proto": (r.protocol or "").upper(),
            "port": r.external_port,
            "to": r.internal_client or "",
        }
        if r.external_port_end and r.external_port_end != r.external_port:
            row["port_end"] = r.external_port_end
        if r.internal_port and r.internal_port != r.external_port:
            row["internal_port"] = r.internal_port
        why = _unreadable("forward", row)
        if why:
            notes.append(f"forward {_rule_text(r)}: {why}")
            continue
        # The file allows whatever is in it, so say which ones nobody chose on purpose.
        remarks = []
        if (r.origin or "").lower() == "upnp":
            remarks.append("a device opened this one itself (UPnP): delete it unless you want it kept")
        risky = policy_mod.risky_ports(
            row["port"], row.get("port_end") or row["port"], row.get("internal_port")
        )
        if risky:
            remarks.append("risky: " + ", ".join(f"{p} ({policy_mod.RISKY_PORTS[p]})" for p in risky))
        forwards.append(
            Forward(
                row["proto"],
                row["port"],
                row["to"],
                row.get("port_end"),
                row.get("internal_port"),
                r.name,
                "; ".join(remarks) or None,
            )
        )
    reservations: list[Reservation] = []
    for res in pool.reservations:
        if res.enabled is False:
            continue  # a reservation in the policy must be on, so one that is off can't be asked for
        why = _unreadable("reservation", {"mac": res.mac or "", "ip": res.ip or ""})
        if why:
            notes.append(f"reservation {res.mac} -> {res.ip}: {why}")
            continue
        mac = norm_mac(res.mac or "") or ""
        reservations.append(Reservation(mac, res.ip or "", names.get(mac) or None))
    upnp = model.upnp_enabled(hub)
    if upnp is None:
        notes.append("upnp: the hub didn't say whether UPnP is on")
    same_radios = len(radios) == 1 and None not in radios
    if not same_radios:
        why = "the hub isn't listing its radios" if not radio_states else "they aren't all on or all off"
        notes.append(f"wifi_radios: {why}")
    if extra:
        notes.append(
            f"firewall_rules: the firewall has {len(extra)} rule(s) the hub didn't make itself "
            "(see `hubctl firewall`)"
        )
    if not pool.dns_servers:
        notes.append("dns_servers: DHCP hands out no DNS server")
    return Policy(
        upnp=upnp,
        wifi_radios=radios.pop() if same_radios else None,
        wps=False,
        open_wifi=False,
        pinholes=False,
        firewall_rules=None if extra else False,
        dns_servers=pool.dns_servers,
        forwards=forwards,
        reservations=reservations,
        notes=tuple(notes),
    )
