#!/usr/bin/env python3
"""Build a short plain + HTML vuln-watch email from scan artifacts."""

from __future__ import annotations

import argparse
import html
import json
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

_ARTIFACTS_DIR = Path(__file__).resolve().parent / "run"

# A fix announced in a USN normally reaches the mirrors within a day or two.
# Still missing after this many days points at a lagging mirror.
MIRROR_LAG_WARN_DAYS = 3


@dataclass
class Report:
    host: str
    stamp: str
    codename: str
    pretty_name: str
    kernel_running: str
    reboot_required: bool
    reboot_pkgs: str
    sctp_blocked: bool
    sctp_loaded: bool
    security_upgradable: list[str] = field(default_factory=list)
    other_upgradable_count: int = 0
    other_upgradable_sample: list[str] = field(default_factory=list)
    usns_apply: list[dict] = field(default_factory=list)
    usns_skip: list[dict] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    third_party: dict[str, list[dict]] = field(default_factory=dict)
    esm_pending: list[dict] = field(default_factory=list)
    stuck_waiting: bool = False
    need_attention: bool = False
    subject_detail: str = "ok"

    def compute_attention(self) -> None:
        self.actions.clear()
        self.warnings.clear()
        self.waiting.clear()
        self.stuck_waiting = False

        if self.reboot_required:
            pkgs = self.reboot_pkgs.strip() or "kernel or related"
            self.actions.append(
                f"Reboot required — updates are installed but not active ({pkgs})."
            )

        if self.security_upgradable:
            n = len(self.security_upgradable)
            self.actions.append(
                f"{n} security-tagged package(s) can be upgraded now."
            )

        if self.third_party:
            n = sum(len(v) for v in self.third_party.values())
            repos = ", ".join(
                f"{repo_label(o)} ({len(v)})" for o, v in sorted(self.third_party.items())
            )
            self.actions.append(
                f"{n} update(s) from third-party repos: {repos}. unattended-upgrades never "
                "installs these and Ubuntu's security notices don't cover them, so upgrade by hand."
            )

        if self.esm_pending:
            names = ", ".join(e["package"] for e in self.esm_pending[:8])
            more = len(self.esm_pending) - 8
            if more > 0:
                names += f" (+{more} more)"
            self.actions.append(
                f"{len(self.esm_pending)} security fix(es) published only for Ubuntu Pro: {names}. "
                "Attach Ubuntu Pro (free for up to 5 machines) to get them, or remove the packages."
            )

        for u in self.usns_apply:
            if not u.get("needs_upgrade"):
                continue
            parts: list[str] = []
            if u.get("ready_count"):
                parts.append(f"{u['ready_count']} package(s) can be upgraded with apt now")
            if u.get("indexed_not_offered_count"):
                parts.append(
                    f"{u['indexed_not_offered_count']} package(s) have the fix on the mirror "
                    "but apt won't upgrade them (phasing, hold or pin?)"
                )
            if u.get("needs_pro_count"):
                parts.append(
                    f"{u['needs_pro_count']} package(s) are fixed only in Ubuntu Pro (ESM) — "
                    "attach Pro or remove the package"
                )
            if parts:
                self.actions.append(f"{u['id']} ({u['title']}) — {'; '.join(parts)}.")

            awaiting = u.get("awaiting_index_count") or 0
            if awaiting:
                age = days_since(u.get("published") or "")
                if age is not None and age >= MIRROR_LAG_WARN_DAYS:
                    self.stuck_waiting = True
                    self.warnings.append(
                        f"{u['id']} ({u['title']}) — Ubuntu announced the fix {age} days ago, "
                        f"but {awaiting} package(s) still can't be downloaded from your mirror. "
                        "The mirror may be lagging: check that the noble-security source points at "
                        "security.ubuntu.com (grep -A1 noble-security /etc/apt/sources.list.d/*.sources)."
                    )
                else:
                    when = f" {age} day(s) ago" if age is not None else ""
                    self.waiting.append(
                        f"{u['id']} ({u['title']}) — fix announced{when} for {awaiting} package(s), "
                        "not on your mirror yet. It installs automatically once it arrives."
                    )

        if not self.sctp_blocked:
            self.warnings.append(
                "SCTP is not blacklisted (relevant while CVE-2026-64564 has no noble package fix)."
            )

        # Fixes that are only waiting on the mirror leave nothing to do, so they
        # don't count as needing attention and don't trigger a mail by themselves.
        self.need_attention = bool(self.actions or self.warnings)

        if self.reboot_required and self.security_upgradable:
            self.subject_detail = "reboot + security updates"
        elif self.reboot_required:
            self.subject_detail = "reboot needed"
        elif self.security_upgradable:
            self.subject_detail = f"{len(self.security_upgradable)} security update(s)"
        elif any(u.get("ready_count") for u in self.usns_apply):
            self.subject_detail = "USN upgrades ready in apt"
        elif self.third_party:
            n = sum(len(v) for v in self.third_party.values())
            self.subject_detail = f"{n} third-party update(s)"
        elif self.esm_pending:
            self.subject_detail = f"{len(self.esm_pending)} security fix(es) need Ubuntu Pro"
        elif any(u.get("needs_pro_count") for u in self.usns_apply):
            self.subject_detail = "USN fix needs Ubuntu Pro (ESM)"
        elif any(u.get("indexed_not_offered_count") for u in self.usns_apply):
            self.subject_detail = "USN fix on mirror but not offered — review apt policy"
        elif self.stuck_waiting:
            self.subject_detail = "USN fix stuck — check apt mirror"
        elif self.warnings:
            self.subject_detail = "review warnings"
        elif self.waiting:
            self.subject_detail = "ok (fix on its way)"
        else:
            self.subject_detail = "ok"


def days_since(published: str) -> int | None:
    """Whole days since an ISO timestamp such as a USN's 'published' field."""
    if not published:
        return None
    try:
        when = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - when).days)


def repo_label(origin: str) -> str:
    """Readable name for an apt origin, e.g. LP-PPA-ondrej-php -> ppa:ondrej/php."""
    if origin.startswith("LP-PPA-"):
        owner, _, name = origin[len("LP-PPA-"):].partition("-")
        return f"ppa:{owner}/{name}" if name else f"ppa:{owner}"
    return origin or "unknown repo"


def is_ubuntu_origin(origin: str) -> bool:
    # Ubuntu, UbuntuESM, UbuntuESMApps: what unattended-upgrades is set up to install.
    return origin.startswith("Ubuntu")


def third_party_upgradable() -> dict[str, list[dict]]:
    """Upgradable packages whose new version comes only from a non-Ubuntu repo, by origin."""
    try:
        import apt  # python3-apt, a dependency of unattended-upgrades
    except ImportError:
        return {}
    by_origin: dict[str, list[dict]] = {}
    try:
        cache = apt.Cache()
    except Exception:
        return {}
    for pkg in cache:
        if not pkg.is_upgradable or pkg.candidate is None:
            continue
        origins = [o.origin for o in pkg.candidate.origins if o.origin and o.origin != "now"]
        if not origins or any(is_ubuntu_origin(o) for o in origins):
            continue
        by_origin.setdefault(origins[0], []).append(
            {
                "name": pkg.shortname,
                "installed": pkg.installed.version if pkg.installed else "?",
                "candidate": pkg.candidate.version,
            }
        )
    for v in by_origin.values():
        v.sort(key=lambda e: e["name"])
    return by_origin


def esm_pending_fixes() -> list[dict]:
    """Security fixes that exist only for Ubuntu Pro and can't install on this host yet."""
    try:
        out = subprocess.check_output(
            ["pro", "security-status", "--format", "json"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        data = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    pending = [
        {
            "package": p.get("package", "?"),
            "version": p.get("version", "?"),
            "service": p.get("service_name", "esm"),
        }
        for p in data.get("packages") or []
        if str(p.get("status", "")).startswith("pending_")  # pending_attach / pending_enable
    ]
    return sorted(pending, key=lambda e: e["package"])


def run(cmd: list[str]) -> str:
    return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)


def installed_packages() -> set[str]:
    return set(installed_versions())


def installed_versions() -> dict[str, str]:
    # Skip removed-but-not-purged packages (dpkg "rc"): only config files are
    # left, so a USN against them is a false positive.
    out = run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}\t${Package}\t${Version}\n"])
    versions: dict[str, str] = {}
    for ln in out.splitlines():
        status, _, rest = ln.partition("\t")
        if not status.startswith("ii"):
            continue
        name, _, ver = rest.partition("\t")
        if name.strip():
            versions[name.strip()] = ver.strip()
    return versions


def dpkg_version_ge(installed: str, required: str) -> bool:
    return (
        subprocess.run(
            ["dpkg", "--compare-versions", installed, "ge", required],
            check=False,
        ).returncode
        == 0
    )


def upgradable_lines() -> list[str]:
    try:
        out = subprocess.check_output(
            ["apt", "list", "--upgradable"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return []
    lines = out.strip().splitlines()
    if lines and lines[0].startswith("Listing"):
        lines = lines[1:]
    return [ln for ln in lines if ln.strip()]


def package_from_apt_line(line: str) -> str:
    return line.split("/", 1)[0].strip()


def apt_candidate_version(package: str) -> str:
    try:
        out = subprocess.check_output(
            ["apt-cache", "policy", package],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return ""
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Candidate:"):
            return line.split(":", 1)[1].strip()
    return ""


def apt_candidates(packages: set[str]) -> dict[str, str]:
    return {pkg: apt_candidate_version(pkg) for pkg in packages}


def is_security_line(line: str) -> bool:
    return "security" in line.lower()


def parse_local_report(text: str) -> dict:
    info: dict = {
        "host": "",
        "stamp": "",
        "codename": "",
        "pretty_name": "",
        "kernel_running": "",
        "reboot_required": False,
        "reboot_pkgs": "",
        "sctp_blocked": False,
        "sctp_loaded": False,
    }
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("host:"):
            info["host"] = line.split(":", 1)[1].strip()
        elif line.startswith("when_utc:"):
            info["stamp"] = line.split(":", 1)[1].strip()
        elif line.startswith("codename:"):
            info["codename"] = line.split(":", 1)[1].strip()
        elif line.startswith("pretty:"):
            info["pretty_name"] = line.split(":", 1)[1].strip()
        elif line.startswith("running:"):
            info["kernel_running"] = line.split(":", 1)[1].strip()
        elif line.startswith("reboot:"):
            val = line.split(":", 1)[1].strip()
            if val.upper().startswith("REQUIRED"):
                info["reboot_required"] = True
                info["reboot_pkgs"] = val.replace("REQUIRED", "", 1).strip(" ()")
        elif line.startswith("sctp:"):
            if "NOT blocked" in line:
                info["sctp_blocked"] = False
            elif "blocked" in line:
                info["sctp_blocked"] = True
        elif line.startswith("sctp_loaded:"):
            info["sctp_loaded"] = "yes" in line.lower()
    return info


def fetch_usn_detail(usn_id: str) -> dict | None:
    url = f"https://ubuntu.com/security/notices/{usn_id}.json"
    req = urllib.request.Request(url, headers={"User-Agent": "ubuntu-vuln-watch/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.load(resp)
    except OSError:
        return None


def usn_fixed_versions(detail: dict, codename: str) -> dict[str, str]:
    rp = detail.get("release_packages") or {}
    fixed: dict[str, str] = {}
    for p in rp.get(codename) or []:
        name = p.get("name")
        ver = p.get("version")
        if name and ver:
            fixed[name] = ver
    return fixed


def is_esm_version(version: str) -> bool:
    """ESM fixes (esm-apps/esm-infra) carry 'esm' in the version, e.g. 1.2-3ubuntu0.1~esm1."""
    return "esm" in version.lower()


def packages_below_usn_fix(
    hit: list[str],
    versions: dict[str, str],
    fixed: dict[str, str],
    upgradable_pkg: set[str],
    candidates: dict[str, str],
) -> list[dict]:
    """Installed USN packages that are not yet at the fixed version in the notice."""
    behind: list[dict] = []
    for pkg in hit:
        installed_ver = versions.get(pkg, "")
        required = fixed.get(pkg)
        if not required:
            continue
        if installed_ver and dpkg_version_ge(installed_ver, required):
            continue
        in_upgradable = pkg in upgradable_pkg
        candidate = candidates.get(pkg, "")
        if in_upgradable:
            state = "ready"
        elif candidate and dpkg_version_ge(candidate, required):
            state = "indexed_not_offered"
        elif is_esm_version(required):
            # Only published in the Ubuntu Pro ESM repos: waiting on the mirror will never help.
            state = "needs_pro"
        else:
            state = "awaiting_index"
        behind.append(
            {
                "name": pkg,
                "installed": installed_ver or "?",
                "fixed": required,
                "candidate": candidate or "?",
                "state": state,
            }
        )
    return behind


def usn_availability_counts(behind: list[dict]) -> dict[str, int]:
    ready = sum(1 for b in behind if b.get("state") == "ready")
    awaiting = sum(1 for b in behind if b.get("state") == "awaiting_index")
    indexed = sum(1 for b in behind if b.get("state") == "indexed_not_offered")
    needs_pro = sum(1 for b in behind if b.get("state") == "needs_pro")
    return {
        "ready_count": ready,
        "awaiting_index_count": awaiting,
        "indexed_not_offered_count": indexed,
        "needs_pro_count": needs_pro,
    }


def suggest_apt_commands(report: Report) -> list[str]:
    cmds: list[str] = []
    usn_ready = any(u.get("ready_count") for u in report.usns_apply)
    usn_indexed = any(u.get("indexed_not_offered_count") for u in report.usns_apply)
    usn_needs_pro = any(u.get("needs_pro_count") for u in report.usns_apply)

    if report.security_upgradable or usn_ready or report.third_party:
        cmds.append("sudo apt update && sudo apt upgrade -y")
    if report.esm_pending:
        cmds.append("sudo pro attach <token>   # free personal token: https://ubuntu.com/pro/dashboard")
    if usn_indexed:
        cmds.append(
            "sudo apt -o APT::Get::Always-Include-Phased-Updates=true upgrade"
        )
    if usn_needs_pro:
        cmds.append("pro status   # ESM-only fixes: 'sudo pro attach <token>' (free for 5 machines)")
        cmds.append("apt-cache rdepends --installed <package>   # or remove it if nothing needs it")
    if report.reboot_required:
        cmds.append("sudo reboot   # after you schedule a window")
    return cmds


def match_usns(
    notices: list[dict],
    codename: str,
    installed: set[str],
    versions: dict[str, str],
    upgradable_pkg: set[str],
) -> tuple[list[dict], list[dict]]:
    apply: list[dict] = []
    skip: list[dict] = []
    for n in notices:
        usn_id = n.get("id") or ""
        detail = fetch_usn_detail(usn_id)
        if not detail:
            skip.append({**n, "reason": "could not fetch USN detail"})
            continue
        fixed = usn_fixed_versions(detail, codename)
        usn_pkgs = set(fixed)
        hit = sorted(installed & usn_pkgs)
        if not hit:
            skip.append({**n, "reason": "no affected packages installed"})
            continue
        candidates = apt_candidates(set(hit))
        behind = packages_below_usn_fix(
            hit, versions, fixed, upgradable_pkg, candidates
        )
        if not behind:
            skip.append({**n, "reason": "installed versions at or above USN fixed versions"})
            continue
        cves = detail.get("cves_ids") or []
        counts = usn_availability_counts(behind)
        apply.append(
            {
                "id": usn_id,
                "title": n.get("title") or detail.get("title") or "",
                "published": n.get("published") or detail.get("published") or "",
                "packages_installed": [b["name"] for b in behind[:8]],
                "packages_more": max(0, len(behind) - 8),
                "needs_upgrade": True,
                "packages_behind": behind[:8],
                "packages_upgradable": sorted(
                    b["name"] for b in behind if b.get("state") == "ready"
                )[:8],
                "cves": cves[:5],
                "url": f"https://ubuntu.com/security/notices/{usn_id}",
                **counts,
            }
        )
    return apply, skip


def plain_text(report: Report, ai_section: str | None) -> str:
    lines: list[str] = []
    lines.append(f"Ubuntu vuln-watch — {report.host}")
    lines.append(f"{report.pretty_name} · {report.codename} · {report.stamp} UTC")
    lines.append(f"Kernel running: {report.kernel_running}")
    lines.append("")

    if ai_section:
        lines.append("--- Summary (Cursor) ---")
        lines.append(ai_section.strip())
        lines.append("")

    lines.append("=== Do on this host ===")
    if report.actions:
        for a in report.actions:
            lines.append(f"• {a}")
        cmds = suggest_apt_commands(report)
        if cmds:
            lines.append("")
            lines.append("Suggested:")
            for cmd in cmds:
                lines.append(f"  {cmd}")
    else:
        lines.append("Nothing to do.")

    if report.waiting:
        lines.append("")
        lines.append("=== Waiting on Ubuntu (nothing to do) ===")
        for w in report.waiting:
            lines.append(f"• {w}")

    if report.warnings:
        lines.append("")
        lines.append("=== Warnings ===")
        for w in report.warnings:
            lines.append(f"• {w}")

    if report.security_upgradable:
        lines.append("")
        lines.append("=== Security upgrades (apt) ===")
        for ln in report.security_upgradable[:20]:
            lines.append(f"  {ln}")
        if len(report.security_upgradable) > 20:
            lines.append(f"  … and {len(report.security_upgradable) - 20} more")

    if report.third_party:
        lines.append("")
        lines.append("=== Third-party updates (not installed automatically) ===")
        for origin, pkgs in sorted(report.third_party.items()):
            lines.append(f"  {repo_label(origin)}:")
            for e in pkgs[:15]:
                lines.append(f"    {e['name']}: {e['installed']} → {e['candidate']}")
            if len(pkgs) > 15:
                lines.append(f"    … and {len(pkgs) - 15} more")

    if report.esm_pending:
        lines.append("")
        lines.append("=== Security fixes only in Ubuntu Pro ===")
        for e in report.esm_pending:
            lines.append(f"  {e['package']} → {e['version']} ({e['service']})")

    if report.usns_apply:
        lines.append("")
        lines.append("=== Security notices (USNs) affecting this host ===")
        lines.append("Ubuntu Security Notices for packages installed here that are older than the fixed version.")
        for u in report.usns_apply:
            tag = "UPGRADE READY" if u.get("ready_count") else "USN APPLIES"
            if u.get("awaiting_index_count") and not u.get("ready_count"):
                tag = "WAITING ON UBUNTU"
            elif u.get("indexed_not_offered_count") and not u.get("ready_count"):
                tag = "IN INDEX — NOT OFFERED"
            elif u.get("needs_pro_count") and not u.get("ready_count"):
                tag = "NEEDS UBUNTU PRO (ESM)"
            lines.append(f"  {u['id']}: {u['title']} [{tag}]")
            lines.append(f"    {u['url']}")
            for b in u.get("packages_behind") or []:
                cand = b.get("candidate", "?")
                state = b.get("state", "")
                state_note = {
                    "ready": "apt upgrade will install",
                    "awaiting_index": f"newest on your mirror is {cand} — fix not there yet",
                    "indexed_not_offered": f"apt Candidate {cand} — at/above fix but not upgradable",
                    "needs_pro": f"apt Candidate {cand} — fix only in Ubuntu Pro ESM",
                }.get(state, "")
                suffix = f" ({state_note})" if state_note else ""
                lines.append(
                    f"    {b['name']}: installed {b['installed']} → USN fixed {b['fixed']}{suffix}"
                )
            if u.get("cves"):
                lines.append(f"    CVEs: {', '.join(u['cves'])}")

    if report.other_upgradable_count:
        lines.append("")
        lines.append(
            f"=== Other upgradable ({report.other_upgradable_count}, non-security) ==="
        )
        lines.append("Ubuntu bug-fix updates, not security fixes. Not urgent: install them with apt upgrade when convenient.")
        for ln in report.other_upgradable_sample:
            lines.append(f"  {package_from_apt_line(ln)}")

    lines.append("")
    lines.append(f"Full scan artifacts: {_ARTIFACTS_DIR}/")
    return "\n".join(lines) + "\n"


def html_report(report: Report, ai_section: str | None) -> str:
    def esc(s: str) -> str:
        return html.escape(s, quote=True)

    action_items = "".join(
        f"<li>{esc(a)}</li>" for a in report.actions
    ) or "<li>Nothing to do.</li>"
    waiting_block = ""
    if report.waiting:
        waiting_items = "".join(f"<li>{esc(w)}</li>" for w in report.waiting)
        waiting_block = f"""
        <h2 style="margin:20px 0 8px;font-size:15px;color:#475569;">Waiting on Ubuntu (nothing to do)</h2>
        <ul style="margin:0;padding-left:20px;color:#475569;">{waiting_items}</ul>
        """
    warn_block = ""
    if report.warnings:
        warn_items = "".join(f"<li>{esc(w)}</li>" for w in report.warnings)
        warn_block = f"""
        <h2 style="margin:20px 0 8px;font-size:15px;color:#b45309;">Warnings</h2>
        <ul style="margin:0;padding-left:20px;color:#92400e;">{warn_items}</ul>
        """

    sec_rows = ""
    for ln in report.security_upgradable[:15]:
        sec_rows += f"<tr><td style='padding:4px 8px;font-family:monospace;font-size:12px;'>{esc(ln)}</td></tr>"

    sec_table = ""
    if sec_rows:
        sec_table = f"""
        <h2 style="margin:20px 0 8px;font-size:15px;">Security upgrades</h2>
        <table style="border-collapse:collapse;width:100%;background:#f8fafc;border:1px solid #e2e8f0;">
        {sec_rows}
        </table>
        """

    usn_cards = ""
    for u in report.usns_apply:
        cves = ", ".join(u.get("cves") or [])
        if u.get("ready_count"):
            badge = ("upgrade ready", "#dc2626")
        elif u.get("awaiting_index_count"):
            badge = ("waiting on Ubuntu", "#64748b")
        elif u.get("indexed_not_offered_count"):
            badge = ("in index — check phasing", "#b45309")
        elif u.get("needs_pro_count"):
            badge = ("needs Ubuntu Pro (ESM)", "#7c3aed")
        else:
            badge = ("review", "#64748b")
        badge_label, badge_bg = badge
        ver_rows = ""
        for b in u.get("packages_behind") or []:
            cand = b.get("candidate", "?")
            state = b.get("state", "")
            extra = ""
            if state == "awaiting_index":
                extra = f" · newest on your mirror: {esc(cand)}"
            elif state == "indexed_not_offered":
                extra = f" · Candidate {esc(cand)} (not in apt upgrade)"
            elif state == "needs_pro":
                extra = f" · apt Candidate {esc(cand)} (ESM only)"
            ver_rows += (
                f"<li style='font-family:monospace;font-size:12px;'>"
                f"{esc(b['name'])}: {esc(b['installed'])} → USN {esc(b['fixed'])}"
                f"{extra}</li>"
            )
        usn_cards += f"""
        <div style="border:1px solid #e2e8f0;border-radius:8px;padding:12px;margin-bottom:10px;">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong>{esc(u['id'])}</strong>
            <span style="background:{badge_bg};color:#fff;font-size:11px;padding:2px 8px;border-radius:999px;">{esc(badge_label)}</span>
          </div>
          <div style="margin-top:6px;color:#334155;">{esc(u['title'])}</div>
          <ul style="margin:8px 0 0;padding-left:20px;color:#64748b;">{ver_rows}</ul>
          {f'<div style="margin-top:4px;font-size:12px;color:#64748b;">CVEs: {esc(cves)}</div>' if cves else ''}
          <div style="margin-top:8px;"><a href="{esc(u['url'])}">{esc(u['url'])}</a></div>
        </div>
        """

    tp_block = ""
    if report.third_party:
        tp_rows = ""
        for origin, pkgs in sorted(report.third_party.items()):
            items = "".join(
                f"<li style='font-family:monospace;font-size:12px;'>{esc(e['name'])}: "
                f"{esc(e['installed'])} → {esc(e['candidate'])}</li>"
                for e in pkgs[:15]
            )
            if len(pkgs) > 15:
                items += f"<li>… and {len(pkgs) - 15} more</li>"
            tp_rows += f"<div style='margin-top:6px;'><strong>{esc(repo_label(origin))}</strong><ul style='margin:4px 0 0;padding-left:20px;color:#64748b;'>{items}</ul></div>"
        tp_block = f"""
        <h2 style="margin:20px 0 4px;font-size:15px;">Third-party updates (not installed automatically)</h2>
        {tp_rows}
        """

    esm_block = ""
    if report.esm_pending:
        esm_items = "".join(
            f"<li style='font-family:monospace;font-size:12px;'>{esc(e['package'])} → "
            f"{esc(e['version'])} ({esc(e['service'])})</li>"
            for e in report.esm_pending
        )
        esm_block = f"""
        <h2 style="margin:20px 0 4px;font-size:15px;">Security fixes only in Ubuntu Pro</h2>
        <ul style="margin:0;padding-left:20px;color:#64748b;">{esm_items}</ul>
        """

    usn_block = ""
    if usn_cards:
        usn_block = f"""
        <h2 style="margin:20px 0 4px;font-size:15px;">Security notices (USNs) affecting this host</h2>
        <p style="margin:0 0 8px;font-size:12px;color:#64748b;">Ubuntu Security Notices for packages installed here that are older than the fixed version.</p>
        {usn_cards}
        """

    ai_block = ""
    if ai_section:
        ai_block = f"""
        <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:12px;margin:16px 0;">
          <div style="font-size:12px;font-weight:600;color:#1d4ed8;margin-bottom:8px;">Cursor summary</div>
          <pre style="white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:12px;margin:0;color:#1e3a8a;">{esc(ai_section.strip())}</pre>
        </div>
        """

    cmd_block = ""
    if report.actions:
        cmds = suggest_apt_commands(report)
        if cmds:
            cmd_block = f"""
        <pre style="background:#0f172a;color:#e2e8f0;padding:12px;border-radius:8px;font-size:12px;overflow-x:auto;">{esc(chr(10).join(cmds))}</pre>
        """

    other_note = ""
    if report.other_upgradable_count:
        sample = ", ".join(
            package_from_apt_line(ln) for ln in report.other_upgradable_sample
        )
        extra = report.other_upgradable_count - len(report.other_upgradable_sample)
        tail = f" (+{extra} more)" if extra > 0 else ""
        other_note = f"""
        <p style="font-size:12px;color:#64748b;margin-top:20px;">
          {report.other_upgradable_count} other non-security upgrades available ({esc(sample)}{tail}).
          Not listed in full — see server artifacts if needed.
        </p>
        """

    status_color = "#dc2626" if report.need_attention else "#059669"
    status_text = "Action suggested" if report.need_attention else "All clear"

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:system-ui,-apple-system,Segoe UI,sans-serif;line-height:1.45;color:#0f172a;max-width:640px;margin:0 auto;padding:16px;">
  <div style="border-bottom:3px solid {status_color};padding-bottom:12px;margin-bottom:16px;">
    <div style="font-size:12px;color:#64748b;text-transform:uppercase;letter-spacing:.04em;">Ubuntu vuln-watch</div>
    <h1 style="margin:8px 0 4px;font-size:20px;">{esc(report.host)}</h1>
    <div style="font-size:13px;color:#475569;">{esc(report.pretty_name)} · kernel {esc(report.kernel_running)}</div>
    <div style="margin-top:8px;font-weight:600;color:{status_color};">{status_text}</div>
  </div>
  {ai_block}
  <h2 style="margin:0 0 8px;font-size:15px;">Do on this host</h2>
  <ul style="margin:0 0 12px;padding-left:20px;">{action_items}</ul>
  {cmd_block}
  {waiting_block}
  {warn_block}
  {sec_table}
  {tp_block}
  {esm_block}
  {usn_block}
  {other_note}
  <p style="font-size:11px;color:#94a3b8;margin-top:24px;">Generated {esc(report.stamp)} UTC · artifacts in {esc(str(_ARTIFACTS_DIR))}/</p>
</body></html>
"""


def send_multipart(
    email_to: str,
    email_from: str | None,
    subject: str,
    plain: str,
    html_body: str,
) -> None:
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.utils import formatdate

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["To"] = email_to
    msg["Date"] = formatdate(localtime=True)
    if email_from:
        msg["From"] = email_from
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    subprocess.run(
        ["/usr/sbin/sendmail", "-t", "-oi"],
        input=msg.as_bytes(),
        check=True,
    )


def build_report(
    local_report_path: Path,
    usn_json_path: Path,
    host: str,
    stamp: str,
    codename: str,
) -> Report:
    local_text = local_report_path.read_text(encoding="utf-8")
    parsed = parse_local_report(local_text)
    usn_data = json.loads(usn_json_path.read_text(encoding="utf-8"))
    notices = usn_data.get("notices") or []

    installed = installed_packages()
    versions = installed_versions()
    up_lines = upgradable_lines()
    upgradable_pkg = {package_from_apt_line(ln) for ln in up_lines}

    security = [ln for ln in up_lines if is_security_line(ln)]
    other = [ln for ln in up_lines if not is_security_line(ln)]

    third_party = third_party_upgradable()
    third_party_pkgs = {e["name"] for v in third_party.values() for e in v}
    other = [ln for ln in other if package_from_apt_line(ln) not in third_party_pkgs]
    esm_pending = esm_pending_fixes()

    usns_apply, usns_skip = match_usns(
        notices, codename, installed, versions, upgradable_pkg
    )

    report = Report(
        host=host or parsed.get("host") or "host",
        stamp=stamp or parsed.get("stamp") or "",
        codename=codename or parsed.get("codename") or "",
        pretty_name=parsed.get("pretty_name") or "",
        kernel_running=parsed.get("kernel_running") or "",
        reboot_required=parsed.get("reboot_required", False),
        reboot_pkgs=parsed.get("reboot_pkgs") or "",
        sctp_blocked=parsed.get("sctp_blocked", False),
        sctp_loaded=parsed.get("sctp_loaded", False),
        security_upgradable=security,
        other_upgradable_count=len(other),
        other_upgradable_sample=[package_from_apt_line(ln) for ln in other[:6]],
        usns_apply=usns_apply,
        usns_skip=usns_skip,
        third_party=third_party,
        esm_pending=esm_pending,
    )
    report.compute_attention()
    return report


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--local-report", type=Path, required=True)
    p.add_argument("--usn-json", type=Path, required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--stamp", required=True)
    p.add_argument("--codename", required=True)
    p.add_argument("--out-plain", type=Path, required=True)
    p.add_argument("--out-html", type=Path, required=True)
    p.add_argument("--out-meta", type=Path, required=True)
    p.add_argument("--ai-file", type=Path, default=None)
    p.add_argument("--send", action="store_true", help="Send via sendmail when allowed")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--mail-only-on-findings", type=int, default=1)
    p.add_argument("--email-to", default="")
    p.add_argument("--email-from", default="")
    args = p.parse_args()

    ai_section = None
    if args.ai_file and args.ai_file.is_file():
        ai_section = args.ai_file.read_text(encoding="utf-8")

    report = build_report(
        args.local_report,
        args.usn_json,
        args.host,
        args.stamp,
        args.codename,
    )

    plain = plain_text(report, ai_section)
    html_body = html_report(report, ai_section)

    args.out_plain.write_text(plain, encoding="utf-8")
    args.out_html.write_text(html_body, encoding="utf-8")
    meta = {
        "need_attention": report.need_attention,
        "subject_detail": report.subject_detail,
        "reboot_required": report.reboot_required,
        "security_upgradable_count": len(report.security_upgradable),
        "usns_apply_count": len(report.usns_apply),
        "other_upgradable_count": report.other_upgradable_count,
        "third_party_upgradable_count": sum(len(v) for v in report.third_party.values()),
        "esm_pending_count": len(report.esm_pending),
    }
    args.out_meta.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    subject = f"[vuln-watch] {report.host}: {report.subject_detail}"
    skip_mail = args.mail_only_on_findings == 1 and not report.need_attention

    if args.dry_run:
        if skip_mail:
            print("Dry-run: would skip mail (MAIL_ONLY_ON_FINDINGS, nothing actionable)")
        else:
            print(f"Dry-run: would send: {subject} → {args.email_to or '(no recipient)'}")
    elif args.send:
        if skip_mail:
            print("No actionable findings; skipping mail (MAIL_ONLY_ON_FINDINGS=1).")
        else:
            if not args.email_to:
                print("missing --email-to", file=sys.stderr)
                return 1
            send_multipart(
                args.email_to,
                args.email_from or None,
                subject,
                plain,
                html_body,
            )
            print(f"Mailed: {subject} → {args.email_to}")

    print(json.dumps(meta))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
